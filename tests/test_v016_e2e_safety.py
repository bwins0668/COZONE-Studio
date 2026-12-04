"""v0.16 end to end, Instagram safety and login across the groups, offline.

Every scenario runs the app's own chain: an offscreen MainWindow (the task list, its filter chips and wait texts,
the notices of mw_safety, the context menu, 登录管理 / 设置 / Cookie 状态 / 平台状态) -> the real Scheduler (its
loop thread; one fake clock: the real time plus an offset the test moves on, also for a restarted window) -> the
worker in this process (``core.worker.run_worker``) -> the real Instagram engine -> gallery-dl's own Instagram
extractors, whose API calls a fake answers per profile (``Accounts``; the media from test_v016_g2_reels' 127.0.0.1
server), or for an anonymous task the real IGClient over HTTP to a fake www.instagram.com on 127.0.0.1
(test_v016_g2_instagram).  The sites that cannot run offline here (抖音, B站, 微博) are scripted workers.  A login
is saved through the login window's own code (``WebLoginBrowser._save`` on a fake session: a session cookie, no
QtWebEngine, no browser).  Kernel updates are counted, never run; the daily probe's worker is a fake.  Shipped
defaults unless a scenario says otherwise: automatic retries 1, automatic kernel updates on, Instagram one task at a
time, Instagram 节奏 on.

* A1 three logged-in profiles sent back to the home page (one after saving files, two before): the cooldown ladder
  30 min / 1 h / 2 h, no retry, no kernel update; the third pauses Instagram (soft_block); the chip's badge, the queued
  rows' wait texts, one persistent notice per state (the soft block's own wording, then 「继续本平台」); a restart keeps
  the cooldown, the ladder and the pause; 「继续本平台」 resumes into the rest of the cooldown, then the tasks run.
* A2 a challenge: 需要验证 (challenge), the other logged-in tasks held, no anonymous request, no update, the
  scheduler's notice once; the row's first entry 「在登录管理里完成验证」 -> 登录管理 -> 「处理验证」 -> the login
  window saves -> the hold ends (also through ``_login_saved``) and all four finish.
* A3 anonymous profiles refused -> 匿名访问受限, 0 retries, one login notice; the first entry 「登录 Instagram 并重试」;
  a login saved in 登录管理 -> 「重试 3 个」 re-queues exactly those; an empty profile in login mode says
  「登录模式：没有符合条件的新作品」, never 「匿名访问受限」.
* A4 three 抖音 failures of one kind -> no kernel update, 「平台多次失败」 once; three B站 ones -> one update; a worker
  that dies after saving files -> 「下载进程意外退出…」, retried, the folder marked, never 完成, a full scan next.
* A5 我使用的平台 (an Instagram task, a YouTube subscription, a 抖音 login file, a paused 微博): 设置 / 登录管理 /
  Cookie 状态 / 平台状态 list those only, 「显示全部平台」 all; the daily probe tests those, never Instagram.
* A6 Instagram 节奏: 30–90 s between profiles, 20 minutes after 3 hours, a pasted single post starts at once, and no
  notice for a rest.
"""
from __future__ import annotations

import queue
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QDateTime
from PySide6.QtNetwork import QNetworkCookie
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit, QMenu, QPushButton

import test_v016_g2_instagram as G2E
from cozone import __version__
from cozone.core import health as H
from cozone.core import login_guard, worker
from cozone.core import scheduler as S
from cozone.core import task_display as TD
from cozone.core.errors import ErrorKind
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskSpec
from cozone.core.probe_urls import PLATFORMS as PROBE_PLATFORMS
from cozone.core.settings import LOGIN_PLATFORMS, PLATFORMS, Settings, login_cookie_file
from cozone.engines import accounts, base
from cozone.engines import gdl_runner as GDL
from cozone.engines import instagram_engine as IG
from cozone.engines.common import INCOMPLETE_FILE
from cozone.gui import login_dialog as ld
from cozone.gui import main_window as mw
from cozone.gui import mw_safety as MS
from cozone.gui import mw_tasks
from test_v016_g2_reels import _abort, cdn  # noqa: F401  (cdn: the 127.0.0.1 media server fixture)
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw, ld)

T_POST = 1_793_000_000                     # taken_at of the newest fake post
IG_URL = "https://www.instagram.com/{}/"

_PROBE_OBSERVATION_LOCK = threading.Lock()


def _record_probe_platform(observed, platform):
    """Parallel probe callbacks have no invocation-order contract; keep every call in registry order.

    This scenario checks scope, duplicates and the Instagram exclusion. Do not discard observations.
    """
    with _PROBE_OBSERVATION_LOCK:
        observed.append(platform)
        observed.sort(key=lambda value: PROBE_PLATFORMS.index(value) if value in PROBE_PLATFORMS
                      else len(PROBE_PLATFORMS))
LOST_RC = 0xC0000005


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def pump(pred, timeout: float = 30.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    QApplication.processEvents()
    return pred()


def log_text(st) -> str:
    return "\n".join(str(m) for _ts, _lv, m in st.logs)


# ====================================================================== the outside world
class Clock:
    """The scheduler's clock: the real time plus an offset the test moves on (cooldowns of hours pass at once)."""

    def __init__(self):
        self.off = 0.0

    def __call__(self) -> float:
        return time.time() + self.off

    def advance(self, secs: float) -> None:
        self.off += float(secs)


class _Pipe:
    def __init__(self, q):
        self.q = q

    def write(self, s):
        for line in str(s).splitlines():
            if line.strip():
                self.q.put(line)

    def flush(self):
        pass


class _Proc:
    pid = 0

    def __init__(self):
        self.q: queue.Queue = queue.Queue()
        self.thread: threading.Thread | None = None
        self.rc = 0
        self.killed = False

    def poll(self):
        return None if self.thread is None or self.thread.is_alive() else self.rc

    def wait(self, timeout=None):
        if self.thread is not None:
            self.thread.join(timeout)
        return self.rc


class Workers:
    """The scheduler's worker processes, in this process: the real ``run_worker`` in a thread - or, for a link with a
    script, what a worker of a site that cannot run offline would print (events) and its exit code."""

    def __init__(self):
        self.runs: list[tuple[str, TaskSpec]] = []
        self.scripts: dict = {}                 # url -> fn(spec, attempt) -> (events, exit code)
        self.procs: list[_Proc] = []
        self.lock = threading.Lock()

    def spawn(self, job=None) -> _Proc:
        p = _Proc()
        with self.lock:
            self.procs.append(p)
        return p

    def feed(self, proc: _Proc, spec: TaskSpec) -> None:
        mine = TaskSpec.from_json(spec.to_json())          # what the worker process reads from its stdin
        with self.lock:
            self.runs.append((spec.id, mine))
            attempt = sum(1 for i, _ in self.runs if i == spec.id)
        script = self.scripts.get(spec.url)

        def run():
            try:
                if script is not None:
                    events, proc.rc = script(mine, attempt)
                    for ev in events:
                        proc.q.put(ev)
                else:
                    worker.run_worker(mine, Emitter(_Pipe(proc.q)))
            except BaseException as e:  # noqa: BLE001 - a dying worker: a line of output, then EOF
                proc.q.put(f"in-process worker died: {type(e).__name__}: {e}")
            finally:
                proc.q.put(None)

        proc.thread = threading.Thread(target=run, daemon=True, name=f"e2e-safety-worker-{spec.id}")
        proc.thread.start()

    @staticmethod
    def events(proc: _Proc):
        while True:
            item = proc.q.get()
            if item is None:
                return
            yield item if isinstance(item, dict) else parse_line(item)

    @staticmethod
    def kill(proc) -> None:
        proc.killed = True                                # (a thread cannot be killed; it ends on its own)

    def count(self, task_id: str) -> int:
        with self.lock:
            return sum(1 for i, _ in self.runs if i == task_id)

    def specs(self, task_id: str) -> list[TaskSpec]:
        with self.lock:
            return [s for i, s in self.runs if i == task_id]

    def join(self, timeout: float = 15.0) -> None:
        for p in list(self.procs):
            p.wait(timeout)


class Accounts:
    """Instagram as gallery-dl's own ``InstagramAPI`` sees it, per profile, with no network: a grid of photo posts and
    a Reels tab per user name; ``raise_at[(user, api)]`` is what that call raises (a redirect), ``on_feed(user)`` runs
    when a profile's grid is read (the pacing scenario lets its profiles take their time there); every call counted."""

    def __init__(self, media_root: str):
        self.cdn = media_root
        self.grid: dict[str, list[str]] = {}
        self.reels: dict[str, list[str]] = {}
        self.raise_at: dict[tuple, Exception] = {}
        self.calls: list[tuple[str, str]] = []
        self.on_feed = None
        self.lock = threading.Lock()

    def add(self, user: str, grid: int = 3, reels: int = 0) -> None:
        tag = "".join(c for c in user if c.isalnum()).upper()[:6]
        self.grid[user] = [f"{tag}P{k:02d}" for k in range(grid)]
        self.reels[user] = [f"{tag}R{k:02d}" for k in range(reels)]

    def _call(self, api: str, user: str) -> None:
        with self.lock:
            self.calls.append((api, user))
        exc = self.raise_at.get((user, api))
        if exc is not None:
            raise exc

    def n_calls(self, api: str, user: str) -> int:
        with self.lock:
            return self.calls.count((api, user))

    def user_dict(self, user: str) -> dict:
        pk = str(4000 + sum(map(ord, user)))
        return {"pk": pk, "id": pk, "username": user, "full_name": user, "is_private": False}

    def owner(self, code: str) -> str:
        for user in self.grid:
            if code in self.grid[user] or code in self.reels[user]:
                return user
        raise LookupError(code)

    def post(self, code: str) -> dict:
        user = self.owner(code)
        order = self.reels[user] + self.grid[user]
        k = order.index(code)
        item = {"pk": str(9_000_000 + sum(map(ord, code)) * 7 + k), "code": code, "taken_at": T_POST - 3600 * k,
                "image_versions2": {"candidates": [{"url": f"{self.cdn}/m/{code}.jpg", "width": 9, "height": 9}]}}
        if code in self.reels[user]:
            item["video_versions"] = [{"url": f"{self.cdn}/m/{code}.mp4", "width": 9, "height": 9}]
            item["media_type"], item["product_type"] = 2, "clips"
        return {**item, "caption": None, "user": self.user_dict(user)}

    def install(self, monkeypatch) -> "Accounts":
        from gallery_dl.extractor import instagram as gig

        fake = self

        def user(api, handle, check_private=True):
            fake._call("user", handle)
            return fake.user_dict(handle)

        def user_feed(api, handle):
            fake._call("user_feed", handle)
            if callable(fake.on_feed):
                fake.on_feed(handle)
            for code in fake.grid.get(handle, ()):
                yield fake.post(code)

        def user_reels(api, handle):
            fake._call("user_reels", handle)
            for code in fake.reels.get(handle, ()):
                yield {"media": {"code": code, "pk": "x"}}

        def media(api, shortcode):
            fake._call("media", fake.owner(shortcode))
            return iter([fake.post(shortcode)])

        def highlights_tray(api, handle):
            fake._call("highlights_tray", handle)
            return []

        def reels_media(api, reel_ids):
            return []                                     # (no stories)

        for name, fn in (("user", user), ("user_feed", user_feed), ("user_reels", user_reels), ("media", media),
                         ("highlights_tray", highlights_tray), ("reels_media", reels_media)):
            monkeypatch.setattr(gig.InstagramAPI, name, fn)
        return self


class FakeSessionLogin(QDialog):
    """The login window (``login_dialog.LoginBrowser``) on a fake session: no QtWebEngine and no browser - "the user
    logs in on the page" puts the platform's session cookie (a real QNetworkCookie) into the window's cookie list,
    then 「保存登录状态」 / 「验证完成，继续下载」 runs the window's own code (``WebLoginBrowser._save``: the export,
    its meta, the hold lifted, 自动, the main window's ``_login_saved``)."""

    decide = ld.WebLoginBrowser.decide
    has_session = ld.WebLoginBrowser.has_session
    _has_cookie = ld.WebLoginBrowser._has_cookie
    export_text = ld.WebLoginBrowser.export_text
    _mine = ld.WebLoginBrowser._mine
    _key = ld.WebLoginBrowser._key
    _added = ld.WebLoginBrowser._added
    _verify_state = ld.WebLoginBrowser._verify_state
    _save = ld.WebLoginBrowser._save

    opened: list = []                    # (platform, verify, url) of every window, in order
    on_page = None                       # fn(window): what the user does on the page before saving
    after_save = None                    # fn(window): right after the window's own save (before it returns)

    def __init__(self, platform, parent=None, settings=None, url=None, verify=False):
        super().__init__(parent)
        self.platform, self.verify = platform, bool(verify)
        self.domains = tuple(ld.COOKIE_DOMAINS[platform])
        self.label = platform
        self.cookies: dict = {}
        self.account: dict = {}
        self.result, self.nickname = "", ""
        self.loaded, self._closed = True, False
        self.address = QLineEdit(url or ld.LOGIN_URLS[platform], self)
        self.messages: list = []

    def refresh_account(self, timeout: float = 4.0) -> dict:
        return self.account

    def _message(self, kind: str, title: str, text: str) -> None:
        self.messages.append((kind, title, text))

    def exec(self) -> int:  # noqa: A003 - QDialog.exec: no modal loop here
        FakeSessionLogin.opened.append((self.platform, self.verify, self.address.text()))
        c = QNetworkCookie(ld.SESSION_KEYS[self.platform].encode(), b"FAKE-SESSION-0001")
        c.setDomain("." + self.domains[0])
        c.setPath("/")
        c.setSecure(True)
        c.setExpirationDate(QDateTime.fromSecsSinceEpoch(2_000_000_000))
        self._added(c)
        if callable(FakeSessionLogin.on_page):
            FakeSessionLogin.on_page(self)
        self._save()
        if callable(FakeSessionLogin.after_save):
            FakeSessionLogin.after_save(self)
        return int(self.result == "saved")


def script_fail(msg: str):
    """A worker of a site that answers with an error each time (one error event, then done)."""
    def run(spec, attempt):
        return ([{"t": "error", "kind": ErrorKind.TRANSIENT.value, "msg": msg},
                 {"t": "done", "ok": 0, "skip": 0, "fail": 0, "incomplete": False}], 0)
    return run


def file_events(folder: Path, names) -> list[dict]:
    """``file`` events of files really written into ``folder`` (the library indexes them)."""
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for name in names:
        p = folder / name
        p.write_bytes(b"\xff\xd8\xff" + name.encode() * 20)
        out.append({"t": "file", "status": "ok", "path": str(p)})
    return out


class World:
    """One offscreen MainWindow on the test's %APPDATA% (restartable), its queue running the workers above."""

    def __init__(self, og_tmp: Path, appdir: Path, monkeypatch, cdn_root: str):
        self.tmp, self.appdir, self.mp = og_tmp, appdir, monkeypatch
        self.out = og_tmp / "dl"
        self.out.mkdir(parents=True, exist_ok=True)
        self.clock = Clock()
        self.workers = Workers()
        self.ig = Accounts(cdn_root).install(monkeypatch)
        self.updates: list[float] = []
        self.anon: list[str] = []
        self.probed: list[list[str]] = []
        self.balloons: list[tuple[str, str]] = []
        self.w: mw.MainWindow | None = None
        mp = monkeypatch
        mp.setenv("NO_PROXY", "127.0.0.1,localhost")
        mp.setattr(base, "DRY_RUN", False)
        base.set_ignore_deleted(False)
        mp.setattr(S, "spawn_worker", self.workers.spawn)
        mp.setattr(S, "feed_spec", self.workers.feed)
        mp.setattr(S, "iter_events", self.workers.events)
        mp.setattr(S, "_kill_tree", self.workers.kill)
        mp.setattr(worker, "_find_ffmpeg", lambda spec: None)
        mp.setattr(S, "THROTTLE_GAP", 0.0)           # (the throttle's real-time gap between two starts)
        clock = self.clock
        real_init = S.Scheduler.__init__

        def init(sched, *a, **k):                     # every scheduler of the test (a restart too) on the fake clock
            real_init(sched, *a, **k)
            sched.clock = clock
        mp.setattr(S.Scheduler, "__init__", init)
        mp.setattr(S, "_default_apply_updates", lambda: self.updates.append(clock()) or {})
        mp.setattr(S, "_updater_last_installed", lambda: 0.0)
        mp.setattr(IG, "make_session", lambda spec, headers=None: self.anon.append(spec.url) or pytest.fail(
            "an anonymous Instagram request"))
        mp.setattr(ld, "_webengine", True)            # (the full build's windows, never QtWebEngine in this process)
        mp.setattr(ld, "LoginBrowser", FakeSessionLogin)
        mp.setattr(mw_tasks, "LoginBrowser", FakeSessionLogin)
        FakeSessionLogin.opened, FakeSessionLogin.on_page, FakeSessionLogin.after_save = [], None, None

    # ---------------------------------------------------------------- the window
    def settings(self, **kw) -> Settings:
        s = Settings.load()
        s.out_dir = str(self.out)
        s.restore_tasks = True                        # (a restart takes the list over)
        s.check_updates = False                       # (no version check: no network)
        s.sub_auto_hours = 0
        s.min_free_gb = 0.0
        s.sleep = {p: 0.0 for p in s.sleep}
        s.captions = False
        s.tray_notify = True
        s.last_seen_version = __version__             # (not the first start after an upgrade)
        for k, v in kw.items():
            setattr(s, k, v)
        return s

    def start(self, **kw) -> mw.MainWindow:
        w = mw.MainWindow(self.settings(**kw))
        self.mp.setattr(w, "_tray_message", lambda title, text, force=False: self.balloons.append((title, text)))
        w._sub_hinted = True                          # (the one-time 「加入订阅」 hint is not looked at here)
        real_probe = w._make_health_probe

        def probe(busy_wait=H.BUSY_WAIT):             # the daily probe's worker: a fake that records the platform
            p = real_probe(busy_wait)

            def runner(spec, timeout=0.0, job=None, on_proc=None):
                _record_probe_platform(self.probed[-1], spec.platform)
                return H.ProbeResult(ok=True, at=time.time(), elapsed=0.01)
            p.runner = runner
            self.probed.append([])
            return p
        w._make_health_probe = probe
        self.w = w
        pump(lambda: False, 0.2)                      # (the start-up hooks)
        return w

    def stop(self) -> None:
        w, self.w = self.w, None
        if w is None:
            return
        QApplication.processEvents()
        w.hide()
        w._shutdown()
        for t in (w._save_timer, w._status_timer):
            t.stop()
        if w.library is not None:
            w.library.close()
        self.workers.join()
        QApplication.processEvents()

    def restart(self, **kw) -> mw.MainWindow:
        self.stop()
        return self.start(**kw)

    # ---------------------------------------------------------------- what the user does
    def paste(self, *urls) -> list:
        """Paste links into the input row and 开始下载; returns their tasks in paste order."""
        w = self.w
        before = set(w.sched.tasks)
        w.input.setPlainText("\n".join(urls))
        w._add_tasks()
        new = [t for i, t in list(w.sched.tasks.items()) if i not in before]
        assert len(new) == len(urls), (w.notices.current, [t.spec.url for t in new])
        return sorted(new, key=lambda t: urls.index(t.spec.url))

    def login(self, platform: str = "instagram") -> FakeSessionLogin:
        """「登录」 of ``platform``'s row in 登录管理: the login window saves the fake session's login."""
        lm = ld.LoginManager(self.w, self.w.s)
        try:
            btn = lm.table.cellWidget(LOGIN_PLATFORMS.index(platform), 2)
            assert btn.text() == "登录", btn.text()
            n = len(FakeSessionLogin.opened)
            btn.click()
            assert len(FakeSessionLogin.opened) == n + 1 and ld.is_logged_in(platform)
            assert lm.table.cellWidget(LOGIN_PLATFORMS.index(platform), 2).text() == "退出登录"
        finally:
            lm.deleteLater()
        return FakeSessionLogin.opened[-1]

    def menu(self, sel, pick: bool = False) -> list[str]:
        """The task list's context menu for ``sel`` (the real ``_context_menu``): its entries; ``pick``: the first
        entry is clicked, as the user would."""
        seen: list = []

        class Recorded(QMenu):                        # (a patched QMenu.exec is never called: a subclass's is)
            def exec(self, *a, **k):
                acts = self.actions()
                seen.append([x.text() for x in acts])
                if pick:
                    acts[0].trigger()
                return None

        with pytest.MonkeyPatch.context() as m:
            m.setattr(mw_tasks, "QMenu", Recorded)
            m.setattr(self.w, "_selected", lambda: list(sel))
            self.w._context_menu(self.w.table.viewport().rect().center())
        return seen[0]

    def press(self, label: str) -> None:
        """Click 「label」 of the persistent notice (on the bar, or underneath a short notice that covers it)."""
        bar = self.w.notices
        if label in bar.action_labels:
            assert bar.trigger_action(bar.action_labels.index(label))
            return
        acts = dict(bar._sticky[2]) if bar._sticky else {}
        assert label in acts, (bar.current, bar.sticky, bar.action_labels)
        acts[label]()

    def keyed(self, key: str) -> list:
        """The history entries of the notice ``key``."""
        return [e for e in self.w.notices.history if getattr(e, "key", "") == key]

    def badge(self, platform: str) -> str:
        self.w._facets_refresh()
        f = self.w.platform_facets.facet(platform)
        return f.badge if f is not None else ""

    def wait_text(self, st) -> str:
        self.w._facets_refresh()
        return self.w.model.waits.get(st.id, "")

    def ended(self, *tasks, timeout: float = 40.0) -> None:
        assert pump(lambda: all(not t.unfinished for t in tasks), timeout), \
            [(t.spec.url, t.status, t.message) for t in tasks]
        pump(lambda: False, 0.3)                      # (the queued signals of the end: notices, chips)

    def finish(self, *tasks, timeout: float = 60.0) -> None:
        """Let ``tasks`` end; Instagram's rests between profiles (节奏) pass on the fake clock whenever nothing of it
        runs."""
        end = time.monotonic() + timeout
        while time.monotonic() < end and any(t.unfinished for t in tasks):
            QApplication.processEvents()
            sched = self.w.sched
            left = sched.rest_until.get("instagram", 0.0) - self.clock()
            if left > 0 and "instagram" not in sched.running_platforms():
                self.clock.advance(left + 1)
                sched.poke()
            time.sleep(0.01)
        self.ended(*tasks, timeout=1.0)


@pytest.fixture()
def world(app, fresh_appdata, og_tmp, monkeypatch, cdn):  # noqa: F811 - (the imported media server fixture)
    accounts._reset_for_tests()
    wd = World(og_tmp, fresh_appdata, monkeypatch, cdn)
    yield wd
    wd.stop()
    login_guard.release("instagram")
    accounts._reset_for_tests()


def profiles(*users) -> list[str]:
    return [IG_URL.format(u) for u in users]


# ====================================================================== A1: soft blocks
def test_a1_soft_blocks_climb_the_ladder_pause_instagram_and_survive_a_restart(world):
    ig = world.ig
    for u in ("acct_a", "acct_b", "acct_c", "acct_d", "acct_e"):
        ig.add(u, grid=3, reels=2)
    ig.raise_at[("acct_a", "user_reels")] = _abort("home")          # after its grid: files saved
    ig.raise_at[("acct_b", "user_feed")] = _abort("home")           # at once: nothing saved
    ig.raise_at[("acct_c", "user_feed")] = _abort("home")
    w = world.start()
    world.login("instagram")
    assert w.s.auto_retry == 1 and w.s.auto_update_kernel and w.s.limits["instagram"] == 1, "shipped defaults"
    a, b, c, d = world.paste(*profiles("acct_a", "acct_b", "acct_c", "acct_d"))
    assert all(t.spec.cookies for t in (a, b, c, d)), "logged-in tasks"

    # ---- 1st: the Reels section is sent back to the home page after the grid's files were saved
    world.ended(a)
    rec = w.sched.soft_blocks()["instagram"]
    assert (rec["n"], rec["section"]) == (1, "Reels")
    assert (a.status, a.incomplete, a.error_reason, a.retries) == (S.DONE, True, "soft_block", 0), a.message
    assert a.message.endswith("（读取 Reels 时被跳回首页，之后的部分没有读取）") and a.ok == 3, a.message
    until1 = w.sched.cooldown_until["instagram"]
    assert abs(until1 - rec["at"] - 1800) < 1
    assert pump(lambda: "冷却到" in w.notices.sticky)
    clock1 = TD.clock_text(until1, world.clock())
    assert w.notices.sticky == (f"Instagram 把请求跳回了首页（读取 Reels 时；通常是请求太频繁），冷却到 {clock1}"
                                "；排队的 3 个任务到时自动开始"), "the soft block's own wording, the queued ones only"
    assert world.badge("instagram") == "限流"
    assert {world.wait_text(t) for t in (b, c, d)} == {f"冷却至 {TD.clock_text(until1)}"}
    assert not pump(lambda: b.status != S.QUEUED, 1.0), "nothing of Instagram starts while it cools down"

    # ---- 2nd (30 minutes later): the grid itself is sent back - nothing saved
    world.clock.advance(1801)
    w.sched.poke()
    world.ended(b)
    rec = w.sched.soft_blocks()["instagram"]
    assert (rec["n"], rec["section"]) == (2, "帖子")
    assert (b.status, b.error_reason, b.retries, b.ok) == (S.FAILED, "soft_block", 0, 0)
    assert b.message == "Instagram 把请求跳回了首页（读取帖子时；通常是请求太频繁）：不自动重试，Instagram 冷却 1 小时"
    until2 = w.sched.cooldown_until["instagram"]
    assert abs(until2 - rec["at"] - 3600) < 1
    clock2 = TD.clock_text(until2, world.clock())
    assert pump(lambda: clock2 in w.notices.sticky)
    assert w.notices.sticky == (f"Instagram 把请求跳回了首页（读取帖子时；通常是请求太频繁），冷却到 {clock2}"
                                "；排队的 2 个任务到时自动开始")

    # ---- 3rd (an hour later): two hours, and Instagram pauses
    world.clock.advance(3601)
    w.sched.poke()
    world.ended(c)
    rec = w.sched.soft_blocks()["instagram"]
    assert rec["n"] == 3 and (c.status, c.error_reason, c.retries) == (S.FAILED, "soft_block", 0)
    assert c.message.endswith("：不自动重试，Instagram 冷却 2 小时"
                              "；连续第 3 次，已自动暂停 Instagram（点「继续本平台」恢复）"), c.message
    until3 = w.sched.cooldown_until["instagram"]
    assert abs(until3 - rec["at"] - 7200) < 1
    assert pump(lambda: "instagram" in w.sched.paused_platforms() and d.status == S.PAUSED)
    assert w.sched.paused_platforms()["instagram"]["reason"] == "soft_block"
    assert pump(lambda: "instagram" in (w.s.paused_platforms or {}), 5), "saved at once (the queued signal)"
    assert Settings.load().paused_platforms["instagram"]["reason"] == "soft_block"
    pause_text = "Instagram 把请求跳回了首页（通常是请求太频繁）。已暂停 Instagram，排队的 1 个任务不会开始"
    assert pump(lambda: w.notices.sticky == pause_text), w.notices.sticky
    assert len(world.keyed("platform:instagram")) == 1, "one persistent notice, updated in place"
    assert dict(w.notices._sticky[2]).keys() == {"继续本平台"}
    assert world.badge("instagram") == "已暂停"
    e = world.paste(IG_URL.format("acct_e"))[0]                     # added later: it waits as well
    assert not pump(lambda: e.status != S.QUEUED, 1.0)
    assert world.wait_text(e) == "已暂停本平台"
    assert world.updates == [] and world.anon == [], "no kernel update, no anonymous request"
    assert [world.workers.count(t.id) for t in (a, b, c, d, e)] == [1, 1, 1, 0, 0]

    # ---- a restart keeps the cooldown, the ladder and the pause
    w = world.restart()
    assert w.sched.paused_platforms()["instagram"]["reason"] == "soft_block"
    assert abs(w.sched.cooldown_until["instagram"] - until3) < 2
    assert w.sched.soft_blocks()["instagram"]["n"] == 3
    restored_pause = "Instagram 把请求跳回了首页（通常是请求太频繁）。已暂停 Instagram，排队的 2 个任务不会开始"
    assert pump(lambda: w.notices.sticky == restored_pause), w.notices.sticky
    d2, e2 = w.sched.tasks[d.id], w.sched.tasks[e.id]
    assert (d2.status, e2.status) == (S.PAUSED, S.QUEUED)
    assert world.badge("instagram") == "已暂停" and world.wait_text(e2) == "已暂停本平台"

    # ---- 「继续本平台」: the pause ends, the cooldown's rest still holds them back
    w._set_paused(False)                                            # (继续队列 after a visible start)
    world.press("继续本平台")
    assert w.sched.paused_platforms() == {} and d2.status == S.QUEUED
    clock3 = TD.clock_text(until3, world.clock())
    assert w.notices.sticky == f"已继续 Instagram，1 个任务重新排队；还在冷却，{clock3} 后自动开始"
    pump(lambda: False, 0.5)
    assert w.notices.sticky.startswith("已继续 Instagram"), "not replaced by the cooldown's own notice"
    assert world.badge("instagram") == "限流" and world.wait_text(e2) == f"冷却至 {TD.clock_text(until3)}"
    assert not pump(lambda: d2.status != S.QUEUED, 1.0)

    # ---- two hours later they run (Instagram 节奏: a rest between the two profiles)
    world.clock.advance(7201)
    w.sched.poke()
    world.ended(d2, timeout=60)
    assert d2.status == S.DONE and d2.ok == 5, d2.message
    assert pump(lambda: "冷却" not in w.notices.sticky), "the cooldown's notice goes when it ends"
    rest = w.sched.rest_until["instagram"] - world.clock()
    assert 25 <= rest <= 90 and e2.status == S.QUEUED, rest
    assert world.wait_text(e2) == f"休息至 {TD.clock_text(w.sched.rest_until['instagram'])}"
    world.clock.advance(rest + 1)
    w.sched.poke()
    world.ended(e2, timeout=60)
    assert e2.status == S.DONE, e2.message
    assert world.updates == [] and world.anon == []
    assert [world.workers.count(t.id) for t in (a, b, c, d, e)] == [1, 1, 1, 1, 1]


# ====================================================================== A2: a challenge
def test_a2_a_challenge_holds_the_logged_in_tasks_until_the_verification_in_login_manager(world):
    ig = world.ig
    users = ("chk_a", "chk_b", "chk_c", "chk_d")
    for u in users:
        ig.add(u, grid=2)
    ig.raise_at[("chk_a", "user_feed")] = _abort("challenge")
    w = world.start()
    world.login("instagram")
    tasks = world.paste(*profiles(*users))
    a = tasks[0]
    assert pump(lambda: a.status == S.NEED_VERIFY), (a.status, a.message)
    pump(lambda: False, 1.2)                                         # (a few scheduler passes)
    assert (a.error_reason, a.retries, a.message) == ("challenge", 0, GDL.IG_CHALLENGE_MSG)
    assert [world.workers.count(t.id) for t in tasks] == [1, 0, 0, 0], "the other logged-in tasks are held"
    assert all(t.status == S.QUEUED for t in tasks[1:]) and login_guard.held("instagram")
    assert world.badge("instagram") == "需验证"
    assert {world.wait_text(t) for t in tasks[1:]} == {"等待验证：在「登录管理」里完成 Instagram 的验证后继续"}
    assert world.anon == [] and world.updates == [], "no anonymous request, no kernel update"
    assert w.sched.cooldown_until.get("instagram", 0.0) < world.clock() and not w.sched._failures
    # the scheduler's notice, once for the new hold (with 「处理验证」)
    told = world.keyed("verify:instagram")
    assert [(e[1], e[2], e.count) for e in told] == [(S.VERIFY_NOTICE_TITLE, S.IG_VERIFY_NOTICE, 1)], told
    assert MS.login_kind(a) == "verify" and not world.keyed("login:instagram"), "no login notice for it"

    # 「在登录管理里完成验证」 -> 登录管理 -> 「处理验证」 -> the login window (verify) -> 「验证完成，继续下载」
    released: list = []
    real_release = w.sched.release_verify
    world.mp.setattr(w.sched, "release_verify", lambda p: released.append(p) or real_release(p))
    during: list = []
    FakeSessionLogin.on_page = lambda win: ig.raise_at.clear()       # (the user solves the challenge on the page)
    FakeSessionLogin.after_save = lambda win: during.append((list(released), login_guard.held("instagram")))
    seen: list = []

    def manager(dlg):                                                # 登录管理: the Instagram row's 「处理验证」
        cell = dlg.table.cellWidget(LOGIN_PLATFORMS.index("instagram"), dlg.COL_ACTIONS)
        buttons = {b.text(): b for b in cell.findChildren(QPushButton)}
        seen.append(sorted(buttons))
        buttons["处理验证"].click()
        return QDialog.Accepted
    world.mp.setattr(ld.LoginManager, "exec", manager)
    entries = world.menu([a], pick=True)
    assert entries[0] == "在登录管理里完成验证" and "处理验证" in seen[0], (entries, seen)
    assert FakeSessionLogin.opened[-1] == ("instagram", True, a.spec.url), "the verify window, on the failed link"
    assert during == [(["instagram"], None)], "the window's save lifts the hold (and _login_saved releases it)"
    assert not login_guard.held("instagram") and "instagram" not in w.sched.held_platforms()
    assert a.status in (S.QUEUED, S.RUNNING, S.DONE), a.status
    assert "需要人工验证" not in w.notices.sticky, w.notices.sticky
    world.finish(*tasks)
    assert [t.status for t in tasks] == [S.DONE] * 4, [(t.status, t.message) for t in tasks]
    assert [world.workers.count(t.id) for t in tasks] == [2, 1, 1, 1]
    assert world.anon == [] and world.updates == []


# ====================================================================== A3: anonymous refusal, one-step login
def test_a3_anonymous_refusals_then_one_login_retries_exactly_those(world):
    site = G2E.FakeInstagramSite()
    try:
        world.mp.setattr(IG, "make_session", site.session)
        world.mp.setattr(IG.IGClient, "pause", lambda self, base=2.0: None)
        ig = world.ig
        ig.add("anon_a", grid=2)
        ig.add("anon_b", grid=1)
        ig.add("anon_c", grid=0)                                     # (nothing in it: login mode finds nothing)
        broken = IG_URL.format("gone_d")
        world.workers.scripts[broken] = lambda spec, attempt: ([
            {"t": "error", "kind": ErrorKind.PERMANENT.value, "msg": "这个 Instagram 主页不存在（可能已注销）"},
            {"t": "done", "ok": 0, "skip": 0, "fail": 0, "incomplete": False}], 0)
        w = world.start()
        tasks = world.paste(*profiles("anon_a", "anon_b", "anon_c"), broken)
        anon, gone = tasks[:3], tasks[3]
        world.finish(*tasks)
        for t in anon:
            assert (t.status, t.error_reason, t.retries) == (S.NEED_LOGIN, "anon_refused", 0), t.message
            assert t.message.startswith("Instagram 在你的网络上拒绝匿名读取 @anon_") and not t.spec.cookies
        assert gone.status == S.FAILED and MS.login_kind(gone) == ""
        assert len(site.hits) <= 2 * len(anon), site.hits
        assert world.updates == [] and w.sched.cooldown_until.get("instagram", 0.0) < world.clock()
        want = "3 个 Instagram 任务需要登录：Instagram 在你的网络上不登录就下不了"
        assert pump(lambda: w.notices.sticky == want), w.notices.sticky
        assert len(world.keyed("login:instagram")) == 1, "one notice for the platform"
        assert world.menu([anon[1]])[0] == "登录 Instagram 并重试"
        assert world.menu([gone])[0] != "登录 Instagram 并重试", "a task that failed for another reason"

        # meanwhile a bulk batch's breaker stopped its Instagram links for want of a login (the bulk queue's report)
        told_bulk: list = []
        dispatcher = w._bulk_dispatcher
        real_saved = dispatcher.login_saved
        world.mp.setattr(dispatcher, "login_saved", lambda p: told_bulk.append(p) or real_saved(p))
        w.bridge.bulk_update.emit({"breaker": {"batch_id": "b1", "name": "links.txt", "platform": "instagram",
                                               "reason": "anon_refused", "pending": 40}})
        assert pump(lambda: w.notices.sticky == "Instagram 匿名访问受限：这批（links.txt）的后续链接已暂停")

        # a login saved in 登录管理 (the login window on a fake session): 「重试 3 个」 re-queues exactly those
        hits = len(site.hits)
        win = world.login("instagram")
        assert win == ("instagram", False, ld.LOGIN_URLS["instagram"])
        assert told_bulk == ["instagram"], "the login also ends the breaker's hold in every batch"
        assert "bulk:breaker:instagram" not in (w.notices._sticky_key, *w.notices.held_keys)
        assert pump(lambda: w.notices.sticky == "Instagram 已登录 · 重试 3 个等待登录的任务"), w.notices.sticky
        assert dict(w.notices._sticky[2]).keys() == {"重试 3 个"}
        world.press("重试 3 个")
        assert all(t.status != S.NEED_LOGIN for t in anon) and gone.status == S.FAILED
        assert world.workers.count(gone.id) == 1, "never retried by the login"
        world.finish(*anon)
        a, b, c = anon
        assert (a.status, a.ok, b.status, b.ok) == (S.DONE, 2, S.DONE, 1), (a.message, b.message)
        assert all(t.spec.cookies for t in anon), "they ran with the new login"
        assert (c.status, c.message, c.error_reason, c.retries) == (S.FAILED, IG.LOGIN_NOTHING, "", 0)
        assert "匿名访问受限" not in c.message and MS.login_kind(c) == ""
        assert len(site.hits) == hits and world.anon == [], "no anonymous request after the login"
        pump(lambda: False, 0.3)
        assert "需要登录" not in w.notices.sticky, w.notices.sticky
        assert [world.workers.count(t.id) for t in tasks] == [2, 2, 2, 1]
    finally:
        site.srv.shutdown()


# ====================================================================== A4: kernel scope, a lost worker
def test_a4_kernel_updates_only_for_a_shared_kernel_and_a_lost_worker_is_retried_never_done(world):
    dy = [f"https://www.douyin.com/user/MS4wLjABAAAAe2eSafety{k}" for k in range(4)]
    bl = [f"https://space.bilibili.com/{9100 + k}" for k in range(3)]
    for u in dy:
        world.workers.scripts[u] = script_fail("抖音作品列表返回了无法解析的数据")

    def bili(spec, attempt):                                         # fails until the kernel was updated
        if attempt == 1:
            return script_fail("哔哩哔哩视频列表返回了无法解析的数据")(spec, attempt)
        folder = world.out / "bilibili" / spec.url.rsplit("/", 1)[-1]
        return file_events(folder, ["BV1e2e.mp4"]) + [{"t": "done", "ok": 1, "skip": 0, "fail": 0}], 0
    for u in bl:
        world.workers.scripts[u] = bili
    w = world.start(auto_retry=0)                                    # (each failure is final at once)
    assert w.s.auto_update_kernel

    # ---- 抖音 (its own downloader): three failures of one kind - no update, 「平台多次失败」 once
    d3 = world.paste(*dy[:3])
    world.ended(*d3)
    assert [t.status for t in d3] == [S.FAILED] * 3 and world.updates == []
    assert pump(lambda: all(t.message.endswith(S.PLATFORM_FAIL_NOTE) for t in d3), 5), [t.message for t in d3]
    d4 = world.paste(dy[3])[0]                                       # one more the same day: no second notice
    world.ended(d4)
    pump(lambda: any(e[1] == "平台多次失败" for e in w.notices.history), 5)
    told = [e for e in w.notices.history if e[1] == "平台多次失败"]
    assert [e[2] for e in told] == [f"抖音 的多个任务连续失败，{S.PLATFORM_FAIL_NOTE}"], told
    assert world.updates == [], "抖音 has no shared kernel to update"

    # ---- B站 (yt-dlp): three failures of one kind - one automatic update, then they run again
    b3 = world.paste(*bl)
    # (the third failure hands all three to the update: wait for their second run, not for the failures)
    assert pump(lambda: all(t.status == S.DONE for t in b3), 60), [(t.status, t.message) for t in b3]
    assert len(world.updates) == 1, world.updates
    assert [(t.status, t.ok) for t in b3] == [(S.DONE, 1)] * 3, [(t.status, t.message) for t in b3]
    assert all("自动更新内核" in log_text(t) for t in b3)

    # ---- a worker that dies after saving files: retried, the folder marked, never 完成
    w.s.auto_retry = 1
    w.cb_incr.setChecked(True)                                       # (只补新内容: the next attempt scans in full)
    url = "https://weibo.com/u/7700000001"
    folder = world.out / "weibo" / "lost_author"

    def weibo(spec, attempt):
        if attempt == 1:                                             # two files, then the process is gone
            return file_events(folder, ["w1.jpg", "w2.jpg"]), LOST_RC
        return [{"t": "file", "status": "skip", "path": str(folder / n)} for n in ("w1.jpg", "w2.jpg")] + \
            file_events(folder, ["w3.jpg"]) + [{"t": "done", "ok": 1, "skip": 2, "fail": 0}], 0
    world.workers.scripts[url] = weibo
    t = world.paste(url)[0]
    assert pump(lambda: world.workers.count(t.id) == 1 and t.retries == 1 and t.status == S.QUEUED), \
        (t.status, t.message)
    assert t.message == "失败，20 秒后自动重试（1/1）：下载进程意外退出（退出码 0xC0000005）"
    assert (t.error_reason, t.interrupted) == ("process_lost", True)
    # (written right after the scheduler's lock, a moment after the task is queued again)
    assert pump(lambda: (folder / INCOMPLETE_FILE).exists(), 5), "the author folder is marked: a full scan next"
    assert "作者文件夹已记下「未完整」" in log_text(t)
    assert "weibo" not in w.sched._failures and len(world.updates) == 1, "no platform failure, no update"
    assert "下载进程意外退出不算平台改版" not in log_text(t), "(retried: not a final failure yet)"
    pump(lambda: False, 0.3)
    assert not any("完成" in str(w.model.index(w.model.rows.index(t), c).data()) for c in range(3)), \
        [w.model.index(w.model.rows.index(t), c).data() for c in range(3)]
    world.clock.advance(21)
    w.sched.poke()
    world.ended(t)
    assert t.status == S.DONE and not t.interrupted, t.message
    second = world.workers.specs(t.id)[1].options
    assert (second.stop_on_existing, second.rescan) == (0, True), "the retry scans the whole profile once"


# ====================================================================== A5: 我使用的平台, the probe's scope
DY_LOGIN = "# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tFALSE\t0\tsessionid\tabc\n"


def shown(table, plats) -> list[str]:
    return [p for r, p in enumerate(plats) if not table.isRowHidden(r)]


def test_a5_my_platforms_in_every_list_and_the_daily_probe_never_instagram(world):
    from cozone.gui.cookie_dialog import CookieStatusDialog
    from cozone.gui.settings_dialog import SettingsDialog

    # v0.18 keeps an explicitly configured platform visible. The other E2E scenarios set every sleep to zero
    # for speed; this visibility scenario needs unmodified defaults to exercise the unused-platform filter.
    w = world.start(sleep=Settings().sleep)
    w._set_paused(True)                                              # (the queue waits: the lists are the point)
    world.paste(IG_URL.format("mine_a"))                             # Instagram: a task
    w.subs.add("https://www.youtube.com/@SomeChannel")               # YouTube: a subscription
    login_cookie_file("douyin").write_text(DY_LOGIN, "utf-8")        # 抖音: a login file (only looked at)
    assert w._pause_platform("weibo") == 0                           # 微博: paused, no task - always listed
    mine = ("instagram", "weibo", "douyin", "youtube")
    assert w._platform_scope()[0] == mine
    rows = 0
    sd = SettingsDialog(w.s, w, tab="concurrency")
    try:
        tables = ((sd.plat, PLATFORMS), (sd.ck, LOGIN_PLATFORMS), (sd.px, PLATFORMS), (sd.quality_table, PLATFORMS))
        for t, plats in tables:
            assert shown(t, plats) == [p for p in mine if p in plats], shown(t, plats)
        from cozone.core.platforms import ADDED          # (v0.17: the new platforms are hidden until used)

        assert sd.show_all_btn.text() == f"显示全部平台（{5 + len(ADDED)}）"
        assert [p for p, cb in sd.my_boxes.items() if cb.isChecked()] == list(mine), "自动: what the lists show"
        assert sd.my_now.text().endswith("Instagram、微博、抖音、YouTube"), sd.my_now.text()
        assert "bt" not in sd.my_boxes, "no BT box: no list has a BT row"
        sd.show_all_btn.click()
        rows += sum(len(shown(t, plats)) for t, plats in tables)
    finally:
        sd.deleteLater()
    lm = ld.LoginManager(w, w.s)
    try:
        assert shown(lm.table, LOGIN_PLATFORMS) == ["instagram", "weibo", "douyin"]
        lm.show_all_btn.click()
        rows += len(shown(lm.table, LOGIN_PLATFORMS))
    finally:
        lm.deleteLater()
    cd = CookieStatusDialog(w, w.s)
    try:
        cd.wait_idle(10)
        assert shown(cd.table, LOGIN_PLATFORMS) == ["instagram", "weibo", "douyin"]
        cd.show_all_btn.click()
        rows += len(shown(cd.table, LOGIN_PLATFORMS))
    finally:
        cd.shutdown()
        cd.deleteLater()
    hd = w._open_health()
    try:
        assert set(shown(hd.table, PROBE_PLATFORMS)) == set(mine)
        hd.show_all_btn.click()
        rows += len(shown(hd.table, PROBE_PLATFORMS))
    finally:
        hd.close()
    assert rows == 3 * len(PLATFORMS) + 3 * len(LOGIN_PLATFORMS) + len(PROBE_PLATFORMS), \
        "「显示全部平台」"

    # the daily probe: 我使用的平台 (the paused 微博 too), never Instagram
    world.probed.clear()
    assert w._health_tick(w._started_at + 1e6) is True
    want = [p for p in PROBE_PLATFORMS if p in ("weibo", "douyin", "youtube")]
    assert pump(lambda: not w._health_running() and world.probed and world.probed[-1] == want, 30), world.probed
    assert pump(lambda: w.health.last_run_at() > 0, 5), "the run was recorded"
    assert "instagram" not in sum(world.probed, [])
    # 每天探测全部平台: still never Instagram by itself
    w.s.health_probe_scope = "all"
    assert w._probe_platforms() == [p for p in PROBE_PLATFORMS if p != "instagram"]


# ====================================================================== A6: Instagram 节奏
def test_a6_instagram_pacing_rests_between_profiles_and_never_holds_a_pasted_single_post(world):
    ig = world.ig
    users = [f"pace_{k}" for k in range(1, 7)]
    for u in users:
        ig.add(u, grid=2)
    ig.add("single_src", grid=2)
    ig.on_feed = lambda user: world.clock.advance(40 * 60)          # (each profile takes 40 minutes)
    w = world.start()
    assert w.s.ig_pacing_config()["mode"] == "on", "the shipped default"
    world.login("instagram")
    tasks = world.paste(*profiles(*users))
    rests: list[float] = []
    for k, t in enumerate(tasks):
        world.ended(t)
        assert t.status == S.DONE, t.message
        # (the rest starts right after the scheduler's lock, a moment after the task ended)
        assert pump(lambda: w.sched.rest_until.get("instagram", 0.0) > world.clock(), 5)
        until = w.sched.rest_until["instagram"]
        rests.append(until - world.clock())
        if k == 0:
            # resting: the queued profiles wait with 「休息至 …」, the chip says 休息, no notice
            nxt = tasks[1]
            assert world.badge("instagram") == "休息"
            assert world.wait_text(nxt) == f"休息至 {TD.clock_text(until)}"
            assert not pump(lambda nxt=nxt: nxt.status != S.QUEUED, 1.0)
            # a pasted single post starts at once, and rests nobody
            single = world.paste(f"https://www.instagram.com/p/{ig.grid['single_src'][0]}/")[0]
            world.ended(single)
            assert single.status == S.DONE and single.ok == 1, single.message
            assert w.sched.rest_until["instagram"] == until and nxt.status == S.QUEUED
        if k + 1 < len(tasks):
            world.clock.advance(rests[-1] + 1)
            w.sched.poke()
    assert all(29 <= r <= 90 for r in rests[:4] + rests[5:]), rests
    assert 1190 <= rests[4] <= 1200, rests
    assert "Instagram 已连续下载 3 小时：休息 20 分钟" in log_text(tasks[4]), log_text(tasks[4])
    assert "Instagram 节奏：休息" in log_text(tasks[0])
    assert not world.keyed("platform:instagram") and not world.keyed("cool:instagram"), "a rest raises no notice"
    assert world.anon == [] and world.updates == []
