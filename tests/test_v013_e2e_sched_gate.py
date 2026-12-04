"""v0.13 end to end through the real scheduler, S3: the first 抖音 login (小号把关) while the scheduler's loop runs real
tasks.  An offscreen MainWindow (subscriptions, the gate, the notice bar, the 订阅 window) -> login_dialog's write path
(``WebLoginBrowser._save`` on test_first_login_gate's stand-in window, test-only cookies; never a real login window or
browser) -> the real Scheduler (loop thread, ``_tick`` / ``_run`` / ``_finish``, ``refresh_spec``) -> the real worker
(``core.worker.run_worker`` in this process through the scheduler's seams: test_v012_e2e_local.InProcWorkers) -> the
real DouyinEngine on test_dy_scroll's client double (one API page per account; the client records whether its cookie
jar carried the login) -> the real MediaDownloader (the 127.0.0.1 site of test_v012_e2e_local) -> the markers.

Three 抖音 subscriptions, two of whose author folders hold the anonymous limit's ``cap`` marker (written by the real
``common.finish_listing``), and a 小红书 subscription whose last run needed a login; a pasted 抖音 profile downloads
(it holds 抖音's one slot, its account answers slowly) while the subscriptions' update tasks wait queued behind it.
Then the user saves a first 抖音 login:

* the queued 抖音 tasks are PAUSED before the cookies file is written; the notice 「保存了抖音登录：3 个…，其中约
  2 个会各做一次完整扫描…；排队中的 3 个任务已先暂停」 with 「先暂停这些订阅」 / 「照常更新」 comes up; the running
  task finishes as it started (no login); 抖音's slot is free again and the scheduler is watched for a while: none of
  the paused tasks starts; 小红书 is untouched (still queued, no login, no notice)
* 「照常更新」: they start, one at a time, with the login in their spec and in the engine's cookie jar; the two capped
  folders are scanned in full once and their ``cap`` markers are gone
* (another run) 「先暂停这些订阅」: the three subscriptions are paused with ``login_paused`` (saved), their tasks stay
  paused and never start; the 订阅 window's 「恢复登录前暂停的订阅」 brings the subscriptions and their tasks back, and
  the tasks run with the login
* a 抖音 subscription task that is running when the login is saved goes on without it; when that attempt fails and the
  scheduler retries it by itself - while the notice waits, or after 「先暂停这些订阅」 - the retry must not take the
  小号 either (it would scan its capped folder in full): it runs with the login once the user let the paused tasks go
(The app-side fixes of this round - 「照常更新」 updating the held subscriptions at once, the gate kept across restarts,
the Cookie 状态 gate - are not what these tests look at.)
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

import test_dy_scroll as TDS
from cozone.core import scheduler as S
from cozone.core import worker
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.scheduler import DONE, PAUSED, QUEUED, RUNNING
from cozone.core.settings import PLATFORMS, Settings, login_cookie_file
from cozone.core.subscriptions import SubscriptionStore
from cozone.engines import accounts, base, common
from cozone.engines import douyin_engine as DYE
from cozone.gui import login_dialog as ld
from cozone.gui import main_window as mw
from cozone.gui import mw_subscriptions as MS
from cozone.gui.main_window import MainWindow
from test_first_login_gate import DY, DY_URL, PASTED, XHS, XHS_URL, FakeLoginWindow, _cap_folder
from test_v012_e2e_local import InProcWorkers, site  # noqa: F401  (site: the module's 127.0.0.1 media site fixture)
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw, ld)

PASTED_SEC = PASTED.rsplit("/", 1)[-1]
# (作者0 / 作者1: the capped folders)
NICKS = {DY[0]: "作者0", DY[1]: "作者1", DY[2]: "作者2", PASTED_SEC: "贴进来的作者"}
WORKS = 3                                  # works of every 抖音 account (one API page)
NOTICE = ("登录：" + MS.GATE_HEAD.format(label="抖音", n=3) + MS.GATE_PAUSED.format(k=3)
          + MS.GATE_SCANS.format(m=2))
FULL_SCAN = "上次未登录时只获取到最新的部分作品：本次已登录，忽略「只补新内容」做一次完整扫描"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def pump(pred, timeout: float = 60.0) -> bool:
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


def aweme(sec: str, k: int) -> dict:
    """Work ``k`` of account ``sec`` (test_dy_scroll's shape, an id and a video address of its own)."""
    n = sorted(NICKS).index(sec)
    return dict(TDS.aw(k), aweme_id=str(7_100_000_000_000_000_000 + n * 1000 + k),
                author={"nickname": NICKS[sec], "sec_uid": sec},
                video={"play_addr": {"url_list": [f"https://cdn.example/{sec}/{k}.mp4"]}})


class FakeDouyin:
    """What ``douyin_engine.DyClient(...)`` makes here: test_dy_scroll.FakeCl answering the profile, the login's own
    account and one API page with every work of the account.  ``logins``: per listing, (sec_uid, whether the client's
    cookie jar carried the login session); ``hold``: accounts whose profile request waits until the event is set."""

    def __init__(self):
        self.logins: list[tuple[str, bool]] = []
        self.hold: dict[str, threading.Event] = {}
        self.waiting: set[str] = set()
        self.fail_once: dict[str, str] = {}       # account -> the error its next works page fails with (once)
        self._lock = threading.Lock()

    def client(self, proxy=None, cookiejar=None, log=None, **kw):
        dy = self
        logged = any(c.name == "sessionid" and c.value for c in (cookiejar or ()))

        class Client(TDS.FakeCl):
            def __init__(self):
                super().__init__([], total=None)
                self.has_login_cookie = logged

            def get_json(self, path, params, timeout=0, retries=3):
                self.api_calls.append(path)
                if path.endswith("/user/profile/self/"):
                    return {"user": {"nickname": "测试小号"}}
                sec = str((params or {}).get("sec_user_id") or "")
                if path.endswith("/user/profile/other/"):
                    with dy._lock:
                        dy.logins.append((sec, logged))
                    ev = dy.hold.get(sec)
                    if ev is not None:
                        dy.waiting.add(sec)
                        ev.wait(60)
                    return {"user": {"nickname": NICKS[sec], "aweme_count": WORKS}}
                if path.endswith("/aweme/post/"):
                    err = dy.fail_once.pop(sec, "")
                    if err:
                        raise RuntimeError(err)
                    return {"aweme_list": [aweme(sec, k) for k in range(WORKS)], "has_more": 0, "max_cursor": 0}
                return {}

        return Client()


class Lines:
    """Every change the scheduler reports (``on_change``, any thread): (task id, status)."""

    def __init__(self, sched):
        self.seen: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        real = sched.on_change

        def spy(st):
            with self._lock:
                self.seen.append((st.id, st.status))
            real(st)

        sched.on_change = spy

    def statuses(self, st) -> list[str]:
        with self._lock:
            return [s for i, s in self.seen if i == st.id]


@pytest.fixture
def env(app, fresh_appdata, og_tmp, monkeypatch, site):  # noqa: F811 - (the imported media site fixture)
    """An offscreen MainWindow whose queue runs the real worker in this process; 抖音 is ``FakeDouyin`` (no hidden
    browser), its videos come from the 127.0.0.1 site; 抖音 one task at a time, 小红书 none (it stays queued)."""
    accounts._reset_for_tests()
    monkeypatch.setattr(base, "DRY_RUN", False)
    base.set_ignore_deleted(False)
    workers = InProcWorkers()
    monkeypatch.setattr(S, "spawn_worker", workers.spawn)
    monkeypatch.setattr(S, "feed_spec", workers.feed)
    monkeypatch.setattr(S, "iter_events", workers.events)
    monkeypatch.setattr(S, "_kill_tree", workers.kill)
    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    monkeypatch.setenv("OG_FORCE_LITE", "1")
    monkeypatch.setenv("OG_DY_SERVICE", "0")
    dy = FakeDouyin()
    monkeypatch.setattr(DYE, "DyClient", dy.client)
    monkeypatch.setattr(DYE, "browser_available", lambda: False)
    monkeypatch.setattr(DYE, "make_session", lambda spec, headers=None: site.session())
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = s.check_updates = s.health_probe = False
    s.sub_auto_hours = 0
    s.stop_on_existing = 3
    s.captions = False
    s.auto_retry = 0
    s.min_free_gb = 0.0
    s.sleep = {p: 0.0 for p in PLATFORMS}
    s.limits = dict(s.limits, douyin=1, xiaohongshu=0)
    w = MainWindow(s)
    w._tray_message = lambda title, text, force=False: None
    lines = Lines(w.sched)
    yield SimpleNamespace(w=w, dy=dy, workers=workers, lines=lines)
    for ev in dy.hold.values():
        ev.set()
    w.hide()
    w._shutdown()
    for t in (w._save_timer, w._status_timer, w._health_timer):
        t.stop()
    if w.library is not None:
        w.library.close()
    workers.join()
    accounts._reset_for_tests()


def setup(env) -> SimpleNamespace:
    """The subscriptions and folders, the pasted profile downloading (held), the update tasks queued behind it."""
    w, dy = env.w, env.dy
    for sec in DY:
        w.subs.add(DY_URL.format(sec))
    w.subs.add(XHS_URL.format(XHS[0]))
    capped = [_cap_folder(w, k, sec) for k, sec in enumerate(DY[:2])]
    w.subs.record_run(XHS_URL.format(XHS[0]), 0, ok=False, error_kind="need_login", error="需要登录")
    dy.hold[PASTED_SEC] = threading.Event()
    pasted = w.sched.add(TaskSpec(url=PASTED, platform="douyin", kind="profile", out_dir=w.s.out_dir,
                                  cookies=w.s.cookie_spec("douyin"), options=TaskOptions(stop_on_existing=3)))
    assert pump(lambda: PASTED_SEC in dy.waiting and pasted.status == RUNNING, 30), (pasted.status, pasted.message)
    before = set(w.sched.tasks)
    assert w.update_subscriptions(list(w.subs.items), auto=True) == (4, 0)
    by_url = {t.spec.url: t for i, t in list(w.sched.tasks.items()) if i not in before}
    t = SimpleNamespace(pasted=pasted, capped=capped, dy=[by_url[DY_URL.format(sec)] for sec in DY],
                        xhs=by_url[XHS_URL.format(XHS[0])])
    assert not pump(lambda: any(x.status != QUEUED for x in t.dy + [t.xhs]), 1.0), "they wait behind the pasted task"
    return t


def save_first_login(env, t) -> dict:
    """「保存登录状态」 of the login window (test-only cookies): -> every task's status at the moment of the write."""
    w = env.w
    seen: dict = {}
    real = ld.atomic_write_text

    def write(path, text):
        seen.update({x.id: x.status for x in w.sched.tasks.values()})
        real(path, text)

    ld.atomic_write_text = write
    try:
        fake = FakeLoginWindow(w, "douyin")
        assert ld.WebLoginBrowser._save(fake) == "saved" and fake.accepted
    finally:
        ld.atomic_write_text = real
    assert login_cookie_file("douyin").is_file() and w.s.cookie_spec("douyin")
    return seen


def gate_holds(env, t) -> None:
    """The paused tasks wait for the choice: the pasted task (no login) is let go and finishes, 抖音's slot is free,
    and the scheduler is watched for a while - none of them starts; 小红书 is untouched."""
    w = env.w
    env.dy.hold[PASTED_SEC].set()
    assert pump(lambda: not t.pasted.unfinished, 30), (t.pasted.status, t.pasted.message)
    assert t.pasted.status == DONE and not t.pasted.spec.cookies, "it finished as it started: without the login"
    assert (PASTED_SEC, False) in env.dy.logins
    w._refresh_queued_specs()                       # (登录管理 closes: the change is seen again, the gate ran already)
    assert not pump(lambda: any(x.status != PAUSED for x in t.dy), 2.5), [(x.status, x.message) for x in t.dy]
    for x in t.dy:
        assert RUNNING not in env.lines.statuses(x) and env.workers.count(x.id) == 0, env.lines.statuses(x)
        assert x.message == MS.GATE_TASK_WAIT
    assert sum(1 for x in w.notices.texts() if x.startswith("登录：保存了抖音登录")) == 1
    untouched(env, t)


def untouched(env, t) -> None:
    w = env.w
    assert t.xhs.status == QUEUED and not t.xhs.spec.cookies and not t.xhs.message.startswith(MS.GATE_NOTE)
    assert env.workers.count(t.xhs.id) == 0 and "xiaohongshu" not in w._gates()
    sub = w.subs.find(XHS_URL.format(XHS[0]))
    assert not sub.paused and not sub.login_paused
    assert not any("小红书登录" in x for x in w.notices.texts())


def ran_with_the_login(env, t) -> None:
    """Every paused task ran once, after the choice, with the login in its spec and in the engine's cookie jar; the
    capped folders were scanned in full once and their ``cap`` markers are gone."""
    w = env.w
    ids = {x.id for x in t.dy}

    def done() -> bool:
        return all(x.status == DONE for x in t.dy) and ids <= w._sub_done
    assert pump(done, 60), [(x.status, x.message) for x in t.dy]
    login = str(login_cookie_file("douyin"))
    for x in t.dy:
        specs = env.workers.specs(x.id)
        assert len(specs) == 1 and specs[0].cookies == {"file": login}, [s.cookies for s in specs]
        assert x.spec.cookies == {"file": login}
        assert "登录账号：测试小号" in log_text(x), log_text(x)
    assert sorted(sec for sec, logged in env.dy.logins if logged) == sorted(DY), env.dy.logins
    for k, x in enumerate(t.dy[:2]):
        assert FULL_SCAN in log_text(x), log_text(x)
        assert not (t.capped[k] / common.INCOMPLETE_FILE).exists(), "the logged-in full scan closed the cap"
        assert len([p for p in t.capped[k].iterdir() if p.suffix == ".mp4"]) == WORKS + 1
    assert FULL_SCAN not in log_text(t.dy[2])
    # they are still the automatic batch's tasks: their works are 「新」 (the pasted task's are not)
    idx, stable = w._indexer, [0]

    def quiet() -> bool:
        stable[0] = stable[0] + 1 if idx.idle() else 0
        return stable[0] >= 5
    assert pump(quiet, 20)
    keys = [w.subs.find(DY_URL.format(sec)).key for sec in DY]
    assert w.library.new_counts() == {k: WORKS for k in keys}, w.library.new_counts()
    untouched(env, t)


def test_s3_go_on_as_usual_after_a_first_login_runs_the_paused_tasks_with_it(env):
    w = env.w
    t = setup(env)
    seen = save_first_login(env, t)
    assert {seen[x.id] for x in t.dy} == {PAUSED}, "paused before the login was written"
    assert seen[t.pasted.id] == RUNNING and seen[t.xhs.id] == QUEUED
    assert w.notices.current == NOTICE, w.notices.current
    assert w.notices.action_labels == [MS.ACTION_GATE_PAUSE, MS.ACTION_GATE_GO]
    gate_holds(env, t)

    assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_GO))     # 「照常更新」
    ran_with_the_login(env, t)
    assert not any(s.paused or s.login_paused for s in w.subs.items)


@pytest.mark.parametrize("when", ["notice waits", "subscriptions paused"])
def test_s3_a_task_running_at_the_first_login_and_retried_later_does_not_take_the_login_before_the_choice(
        env, monkeypatch, when):
    """「正在运行的照旧不带登录跑完」 (the plan): a 抖音 subscription task that runs while the first login is saved goes
    on without it.  When that attempt then fails (a passing 502) and the scheduler retries it by itself - while the
    notice still waits, or after 「先暂停这些订阅」 paused its subscription - the retry must not take the 小号 either:
    it would scan the capped folder in full with it, the very thing the gate is for.  It runs with the login once the
    user let the paused tasks go (「照常更新」 / 「恢复登录前暂停的订阅」)."""
    w, dy = env.w, env.dy
    monkeypatch.setattr(S, "RETRY_DELAY", 0.05)                      # (the automatic retry 50 ms after the failure)
    w.s.auto_retry = 1
    subs = [w.subs.add(DY_URL.format(sec))[0] for sec in DY[:2]]
    capped = _cap_folder(w, 0, DY[0])
    dy.hold[DY[0]] = threading.Event()
    dy.fail_once[DY[0]] = "HTTP 502 Bad Gateway（测试）"
    before = set(w.sched.tasks)
    assert w.update_subscriptions(subs, auto=True) == (2, 0)
    t0, t1 = [t for i, t in list(w.sched.tasks.items()) if i not in before]
    assert (t0.spec.url, t1.spec.url) == (subs[0].url, subs[1].url)
    assert pump(lambda: DY[0] in dy.waiting and t0.status == RUNNING, 30), (t0.status, t0.message)
    seen = save_first_login(env, None)
    assert (seen[t0.id], seen[t1.id]) == (RUNNING, PAUSED)
    assert w.notices.current == ("登录：" + MS.GATE_HEAD.format(label="抖音", n=2) + MS.GATE_PAUSED.format(k=1)
                                 + MS.GATE_SCANS.format(m=1)), w.notices.current
    if when == "subscriptions paused":
        assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_PAUSE))  # 「先暂停这些订阅」
        assert all(s.paused and s.login_paused for s in subs)
    dy.hold[DY[0]].set()                     # the running attempt goes on, without the login, and fails once
    assert pump(lambda: t0.retries == 1, 30), (t0.status, t0.message)
    assert (DY[0], False) in dy.logins and env.workers.specs(t0.id)[0].cookies is None
    pump(lambda: False, 2.5)                 # (the scheduler is watched for a while)
    assert [x for x in dy.logins if x[1]] == [], ("an automatic retry took the 小号 before the user chose",
                                                  t0.status, t0.message, dy.logins)
    assert (capped / common.INCOMPLETE_FILE).exists(), "the capped folder was not scanned with the login"
    assert t1.status == PAUSED and env.workers.count(t1.id) == 0

    if when == "notice waits":
        assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_GO))     # 「照常更新」
    else:
        assert w._restore_login_paused().startswith(MS.GATE_RESTORED.format(n=2))   # 「恢复登录前暂停的订阅」
    assert pump(lambda: t0.status == DONE and t1.status == DONE, 60), [(x.status, x.message) for x in (t0, t1)]
    login = {"file": str(login_cookie_file("douyin"))}
    assert env.workers.specs(t0.id)[-1].cookies == login and env.workers.specs(t1.id)[-1].cookies == login
    assert FULL_SCAN in log_text(t0) and not (capped / common.INCOMPLETE_FILE).exists()


def test_s3_pause_these_subscriptions_then_restore_them_with_their_tasks(env):
    w = env.w
    t = setup(env)
    save_first_login(env, t)
    assert w.notices.current == NOTICE, w.notices.current
    gate_holds(env, t)

    assert w.notices.trigger_action(w.notices.action_labels.index(MS.ACTION_GATE_PAUSE))  # 「先暂停这些订阅」
    subs = [w.subs.find(DY_URL.format(sec)) for sec in DY]
    assert all(s.paused and s.login_paused > 0 for s in subs), subs
    saved = SubscriptionStore.load()
    assert sorted(s.ident for s in saved.items if s.login_paused) == sorted(DY), "the record is saved"
    assert not pump(lambda: any(x.status != PAUSED for x in t.dy), 2.0), [(x.status, x.message) for x in t.dy]
    assert all(x.message == MS.GATE_TASK_SUBS and env.workers.count(x.id) == 0 for x in t.dy)
    untouched(env, t)

    dlg = w._open_subscriptions()                    # the 订阅 window: 「恢复登录前暂停的订阅」
    try:
        assert dlg.btn_restore_login.isVisible() and dlg.btn_restore_login.text() == "恢复登录前暂停的订阅"
        text = dlg.restore_login_paused()
        assert text == MS.GATE_RESTORED.format(n=3) + MS.GATE_RESTORED_TASKS.format(k=3), text
    finally:
        dlg.close()
    assert all(not s.paused and not s.login_paused for s in subs)
    assert not any(s.login_paused for s in SubscriptionStore.load().items)
    ran_with_the_login(env, t)
