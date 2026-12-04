"""v0.16 G1: the two labelled filter rows of the main window (状态 single choice incl. 需要处理, 平台 several with Ctrl,
counts and badges), the hidden v0.15 combos kept in step both ways, the choice remembered in ui_state.ini, the platform
chip's menu, toolbar buttons acting on the rows shown with their scope in the label, the notice for an added task the
filter hides, the empty-list text and what a queued row waits for (display only)."""
from __future__ import annotations

import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import task_display as TD
from cozone.core.models import TaskSpec
from cozone.core.scheduler import CANCELED, DONE, FAILED, NEED_LOGIN, PAUSED, QUEUED, RUNNING
from cozone.core.settings import Settings
from cozone.gui import main_window as mw
from cozone.gui import mw_tasks as MT
from cozone.gui import task_model as TM
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _window(og_tmp) -> mw.MainWindow:
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates = str(og_tmp / "dl"), False, False
    w = mw.MainWindow(s)
    w._set_paused(True)
    return w


@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    w = _window(og_tmp)
    yield w
    w.sched.shutdown()
    w._save_tasks(force=True)
    if w._indexer is not None:
        w._indexer.stop()


URL = {"instagram": "https://www.instagram.com/u{i}/", "douyin": "https://www.douyin.com/user/MS4wLjABAAAA{i}",
       "xiaohongshu": "https://www.xiaohongshu.com/user/profile/5f00000000000000000000{i:02d}",
       "x": "https://x.com/u{i}/status/{i}"}


def _add(w, platform: str, i: int, status: str = QUEUED, **fields):
    kind = "single" if platform == "x" else "profile"
    st = w.sched.add(TaskSpec(url=URL[platform].format(i=i), platform=platform, kind=kind, out_dir=w.s.out_dir))
    st.status = status
    for k, v in fields.items():
        setattr(st, k, v)
    if status in (DONE, FAILED, CANCELED, NEED_LOGIN):
        st.ended = time.time()
    w.bridge.changed.emit(st)
    return st


def _settle(w):
    QApplication.processEvents()
    w._facets_refresh()


def _shown(w):
    return {w.proxy.task_at(r).id for r in range(w.proxy.rowCount())}


def _counts(model):
    return {f.key: f.count for f in model.facets()}


# ====================================================================== chips, counts, combos
def test_status_and_platform_chips_count_and_filter(win):
    w = win
    a = _add(w, "instagram", 1, RUNNING, total=5, ok=1)
    b = _add(w, "instagram", 2, DONE, total=3, ok=3, incomplete=True)
    c = _add(w, "douyin", 3, FAILED)
    d = _add(w, "douyin", 4, DONE, total=2, ok=1, fail=1)
    e = _add(w, "x", 5)
    _settle(w)
    assert w.status_chips.title == "状态" and w.platform_chips.title == "平台"
    assert _counts(w.status_facets) == {"running": 1, "queued": 1, "action": 3, "done": 2, "paused": 0}
    assert w.status_facets.total() == 5
    assert [f.key for f in w.platform_facets.facets()] == ["instagram", "x", "douyin"], "registry order, with tasks"
    assert _counts(w.platform_facets) == {"instagram": 2, "x": 1, "douyin": 2}
    # 需要处理: failed, incomplete and partly failed rows; the hidden combo follows the chip
    w.status_facets.pick("action")
    assert _shown(w) == {b.id, c.id, d.id}
    assert w.filter_status.currentText() == "需要处理" and w.filter_count.text() == "显示 3 / 5"
    # Ctrl+click: two platforms (the status choice stays); the platform combo shows 全部 for several
    w.platform_facets.pick("instagram")
    assert _shown(w) == {b.id} and w.filter_platform.currentData() == "instagram"
    w.platform_facets.pick("douyin", add=True)
    assert _shown(w) == {b.id, c.id, d.id} and w.filter_platform.currentIndex() == 0
    _settle(w)
    # the chips count within the other row's choice
    assert _counts(w.status_facets)["action"] == 3 and _counts(w.status_facets)["running"] == 1
    assert _counts(w.platform_facets) == {"instagram": 1, "x": 0, "douyin": 2}
    # 清除 resets chips, combos and the proxy
    w.filter_clear.click()
    assert not w.status_facets.selection() and not w.platform_facets.selection() and not w.proxy.active
    assert w.filter_status.currentIndex() == 0 and w.filter_platform.currentIndex() == 0 and len(_shown(w)) == 5
    assert a.id in _shown(w) and e.id in _shown(w)


def test_hidden_combos_drive_the_chips(win):
    """Older callers pick filters through the hidden combos: the chips show the same choice, an entry without a chip
    of its own (失败) as an extra chip while it is chosen."""
    w = win
    _add(w, "instagram", 1, FAILED)
    _add(w, "douyin", 2, DONE, total=1, ok=1)
    _settle(w)
    assert w.filter_status.isHidden() and w.filter_platform.isHidden() and not w.filter_source.isHidden()
    labels = [w.filter_status.itemText(k) for k in range(w.filter_status.count())]
    w.filter_status.setCurrentIndex(labels.index("已完成"))
    assert w.status_facets.selection() == {"done"} and w.proxy.rowCount() == 1
    w.filter_status.setCurrentIndex(labels.index("失败"))
    key = f"combo:{labels.index('失败')}"
    assert w.status_facets.selection() == {key} and w.proxy.rowCount() == 1
    extra = w.status_facets.facet(key)
    assert extra is not None and extra.label == "失败" and extra.count == 1
    w.filter_platform.setCurrentIndex(w.filter_platform.findData("douyin"))
    assert w.platform_facets.selection() == {"douyin"} and w.proxy.rowCount() == 0
    assert w.empty_hint.text() == MT.EMPTY_FILTER and not w.empty_hint.isHidden()
    w.filter_status.setCurrentIndex(0)
    w.filter_platform.setCurrentIndex(0)
    assert not w.status_facets.selection() and not w.platform_facets.selection() and w.proxy.rowCount() == 2


def test_empty_list_says_how_to_start(win):
    w = win
    QApplication.processEvents()
    w._update_filter_count()
    assert w.empty_hint.text() == MT.EMPTY_LIST and not w.empty_hint.isHidden()
    _add(w, "x", 1)
    QApplication.processEvents()
    assert w.empty_hint.isHidden()


def test_the_choice_is_remembered_in_ui_state(app, fresh_appdata, og_tmp):
    w = _window(og_tmp)
    try:
        _add(w, "instagram", 1)
        _add(w, "douyin", 2)
        QApplication.processEvents()
        w.status_facets.pick("queued")
        w.platform_facets.pick("instagram")
        w.platform_facets.pick("douyin", add=True)
        w.filter_source.setCurrentIndex(w.filter_source.findData(TM.SOURCE_BULK))
        w._set_log_open(True)
        w._save_ui_state()
    finally:
        w.sched.shutdown()
    w2 = _window(og_tmp)
    try:
        assert w2.status_facets.selection() == {"queued"}
        assert w2.platform_facets.selection() == {"instagram", "douyin"}
        assert w2.proxy.platforms == {"instagram", "douyin"} and w2.proxy.statuses == frozenset({QUEUED})
        assert w2.filter_source.currentData() == TM.SOURCE_BULK and w2.proxy.source == TM.SOURCE_BULK
        assert w2._log_open is True
        st = w2._ui_settings()
        assert {"filter/status", "filter/platforms", "filter/source", "log/open"} <= set(st.allKeys())
    finally:
        w2.sched.shutdown()


# ====================================================================== buttons on the rows shown
def test_retry_and_clear_act_on_the_rows_shown_and_say_so(win, monkeypatch):
    """18 tasks over three platforms, 6 shown: 重试失败 / 清除完成 act on the shown rows only (v0.15: on all 9)."""
    w = win
    monkeypatch.setattr(type(w), "_gate_retry_note", lambda self, t: "")
    plats = ("instagram", "douyin", "xiaohongshu")
    made = {p: [] for p in plats}
    for i in range(18):
        p = plats[i % 3]
        status = (FAILED, DONE, QUEUED)[(i // 3) % 3]
        made[p].append(_add(w, p, i, status, total=1, ok=1 if status == DONE else 0))
    _settle(w)
    assert sum(t.status == FAILED for t in w.sched.tasks.values()) == 6
    assert w.retry_act.text() == "重试失败" and w.clear_act.text() == "清除完成"
    w.platform_facets.pick("xiaohongshu")
    _settle(w)
    assert len(_shown(w)) == 6
    assert w.retry_act.text() == "重试失败（小红书 2）" and w.clear_act.text() == "清除完成（小红书 2）"
    failed = [t for t in made["xiaohongshu"] if t.status == FAILED]
    assert w._retry_failed_scoped() == 2
    assert len(failed) == 2 and all(t.status == QUEUED for t in failed)
    assert sum(t.status == FAILED for t in w.sched.tasks.values()) == 4, "the hidden failed rows stay as they are"
    assert w._clear_finished_scoped() == 2
    assert sum(t.status == DONE for t in w.sched.tasks.values()) == 4 and len(w.sched.tasks) == 16
    # without a filter: every row, as before
    w.filter_clear.click()
    _settle(w)
    assert w.retry_act.text() == "重试失败"
    assert w._retry_failed_scoped() == 4


def test_retry_menu_offers_complete_incomplete(win, monkeypatch):
    w = win
    inc = [_add(w, "instagram", i, DONE, total=3, ok=3, incomplete=True) for i in range(3)]
    _add(w, "douyin", 9, FAILED)
    _settle(w)
    for t in inc:
        t.spec.options.stop_on_existing = 10
    w._fill_retry_menu()
    texts = [a.text() for a in w.retry_menu.actions() if not a.isSeparator()]
    assert texts == ["重试失败", "补齐不完整（3）", "重试全部失败"], texts
    asked = []
    monkeypatch.setattr(type(w), "_confirm", lambda self, title, text, ok, danger=False: asked.append(text) or False)
    assert w._complete_incomplete() == 0 and all(t.status == DONE for t in inc), "cancel: nothing is queued"
    assert "补齐 3 个不完整的任务" in asked[0] and "完整扫描" in asked[0] and "Instagram" in asked[0]
    monkeypatch.setattr(type(w), "_confirm", lambda self, title, text, ok, danger=False: True)
    assert w._complete_incomplete() == 3
    # v0.17: one full scan through the scheduler; the task's own 「只补新内容」 is left as it was
    assert all(t.status == QUEUED and t.interrupted and t.spec.options.stop_on_existing == 10
               for t in inc), "a full scan, queued"


def test_clear_finished_asks_about_rows_that_need_a_look(win, monkeypatch):
    w = win
    ok = [_add(w, "x", i, DONE, total=1, ok=1) for i in range(3)]
    inc = _add(w, "instagram", 7, DONE, total=2, ok=2, incomplete=True)
    part = _add(w, "douyin", 8, DONE, total=2, ok=1, fail=1)
    _settle(w)
    seen = []

    def choose(self, title, text, buttons, default):
        seen.append((text, buttons, default))
        return answer[0]

    monkeypatch.setattr(type(w), "_choose", choose)
    answer = [""]
    assert w._clear_finished() == 0 and len(w.sched.tasks) == 5, "取消: nothing leaves"
    text, buttons, default = seen[-1]
    assert "2 个需要处理" in text and default == "keep"
    assert [b[1] for b in buttons] == ["只清除其余 3 个", "全部清除（5 个）"]
    answer = ["keep"]
    assert w._clear_finished() == 3
    assert set(w.sched.tasks) == {inc.id, part.id} and "保留了 2 个需要处理的" in w.notices.current
    assert all(t.id not in w.sched.tasks for t in ok)
    answer = ["all"]
    assert w._clear_finished() == 2 and not w.sched.tasks


# ====================================================================== the platform chip's menu and badges
class _Menu(MT.QMenu):
    last = None

    def exec(self, *a, **k):                       # a real exec() would block in a nested event loop
        _Menu.last = self


def test_platform_chip_menu_pauses_for_good_and_the_badge_shows_it(win, monkeypatch):
    w = win
    a = _add(w, "instagram", 1)
    _add(w, "instagram", 2, FAILED)
    _add(w, "instagram", 3, DONE, total=1, ok=1)
    _settle(w)
    monkeypatch.setattr(MT, "QMenu", _Menu)
    w._platform_chip_menu("instagram", w.mapToGlobal(w.rect().center()))
    acts = {x.text(): x for x in _Menu.last.actions() if not x.isSeparator()}
    assert list(acts) == ["暂停本平台（Instagram）", "重试失败（Instagram 1）", "清除已完成（Instagram 1）",
                          "只看 Instagram"], list(acts)
    acts["暂停本平台（Instagram）"].trigger()
    QApplication.processEvents()
    assert "instagram" in w.sched.paused_platforms() and a.status == "paused"
    _settle(w)
    f = w.platform_facets.facet("instagram")
    assert f.badge == "已暂停" and "已暂停" in f.tooltip
    w._platform_chip_menu("instagram", w.mapToGlobal(w.rect().center()))
    acts = {x.text(): x for x in _Menu.last.actions() if not x.isSeparator()}
    assert "继续本平台（Instagram）" in acts and "暂停本平台（Instagram）" not in acts
    acts["只看 Instagram"].trigger()
    assert w.platform_facets.selection() == {"instagram"}
    # a task of the paused platform added now waits too, and its row says why
    late = _add(w, "instagram", 4)
    w._update_status()
    QApplication.processEvents()
    assert late.status == QUEUED and w.model.waits.get(late.id) == "已暂停本平台"
    assert w.model.data(w.model.index(w.model._index[late.id], TM.COL_INFO)) == "已暂停本平台"
    assert late.message == "", "display only: never written into the task"
    acts["继续本平台（Instagram）"].trigger()
    w._update_status()
    QApplication.processEvents()
    assert "instagram" not in w.sched.paused_platforms() and late.id not in w.model.waits


def test_cooldown_badge_and_queued_rows_wait_texts(win, monkeypatch):
    w = win
    q1 = _add(w, "instagram", 1)
    q2 = _add(w, "instagram", 2)
    one = _add(w, "x", 3)
    QApplication.processEvents()
    until = time.time() + 3600
    states = {"instagram": ("cooldown", until), "x": ("rest", until)}
    monkeypatch.setattr(type(w.sched), "platform_states", lambda self, *a, **k: dict(states))
    w._update_status()
    QApplication.processEvents()
    clock = TD.clock_text(until)
    assert w.model.waits[q1.id] == w.model.waits[q2.id] == f"冷却至 {clock}"
    assert one.id not in w.model.waits, "a rest only holds listings back: a single work shows no rest text"
    assert w.platform_facets.facet("instagram").badge == "限流"
    # a verification hold only stops tasks that carry a login
    states = {"instagram": ("held", None)}
    q1.spec.cookies = {"file": "c.txt"}
    w._update_status()
    QApplication.processEvents()
    assert w.model.waits.get(q1.id, "").startswith("等待验证") and q2.id not in w.model.waits
    # 同时只下 N 个
    states = {"instagram": ("full", None)}
    w.s.limits["instagram"] = 1
    w._update_status()
    QApplication.processEvents()
    assert w.model.waits[q2.id] == "等待中：Instagram 同时只下 1 个"
    assert q2.message == ""


# ====================================================================== an added task the filter hides
def test_an_added_task_the_filter_hides_is_announced(win):
    w = win
    _add(w, "instagram", 1)
    QApplication.processEvents()
    w._facets_refresh()          # (start-up done: rows from now on are 「added」)
    w.platform_facets.pick("instagram")
    w.input.setPlainText("https://www.douyin.com/user/MS4wLjABAAAAzzzz")
    w._add_tasks()
    QApplication.processEvents()
    t0 = time.time()
    while "当前筛选没有显示" not in w.notices.current and time.time() - t0 < 3:
        QApplication.processEvents()
        time.sleep(0.02)
    assert w.notices.current == "已添加 1 个任务（抖音），当前筛选没有显示它"
    assert w.notices.action_labels == ["显示全部"]
    w.notices.trigger_action(0)
    assert not w.proxy.active and w.proxy.rowCount() == 2


# ====================================================================== the busy bars' timer
def test_animation_runs_only_for_a_shown_window_with_busy_rows(win):
    from cozone.gui.frame_clock import FrameClock

    w = win
    # Presentation is intentionally disabled on offscreen QPA by default. This
    # functional test opts into the real clock's supported headless test mode.
    w._init_task_animation(clock=FrameClock(w, policy=w.motion_policy, allow_offscreen=True))
    w.resize(900, 500)
    w.set_workspace("downloads")  # v0.26: exercise the visible task table.
    w.show()
    QApplication.processEvents()
    done = _add(w, "x", 1, DONE, total=1, ok=1)
    QApplication.processEvents()
    w._anim_check()
    assert not w._anim_timer.isActive(), "no busy row: no timer"
    busy = _add(w, "instagram", 2, RUNNING, total=5, ok=3)      # a profile still read: a sliding block
    QApplication.processEvents()
    assert TM.busy_row(busy) and w._anim_timer.isActive()
    frames = w.__dict__.get("_anim_frames", 0)
    t0 = time.time()
    while time.time() - t0 < 0.5:
        QApplication.processEvents()
        time.sleep(0.01)
    assert w.__dict__.get("_anim_frames", 0) > frames
    w.hide()
    QApplication.processEvents()
    assert not w._anim_timer.isActive(), "a hidden window paints no frames"
    w.show()
    QApplication.processEvents()
    assert w._anim_timer.isActive()
    busy.status, busy.ended = DONE, time.time()
    w.bridge.changed.emit(busy)
    QApplication.processEvents()
    w._update_status()
    assert not w._anim_timer.isActive()
    assert done.status == DONE
    w.hide()


# ====================================================================== review additions
def test_chip_counts_follow_rows_as_they_come_change_and_go(win):
    """The chips' counts are kept incrementally (TaskModel.facet_counts): rows sharing a status count up, a status
    change moves one, removed rows leave - always what a full recount says."""
    w = win
    q = [_add(w, "instagram", i) for i in range(3)]
    for i in range(2):
        _add(w, "douyin", 10 + i, DONE, total=1, ok=1)
    _settle(w)
    assert _counts(w.status_facets) == {"running": 0, "queued": 3, "action": 0, "done": 2, "paused": 0}
    assert _counts(w.platform_facets) == {"instagram": 3, "douyin": 2} and w.status_facets.total() == 5
    w._pause_tasks(q[:1])
    _settle(w)
    assert _counts(w.status_facets)["queued"] == 2 and _counts(w.status_facets)["paused"] == 1
    assert w._clear_finished() == 2
    _settle(w)
    assert _counts(w.status_facets) == {"running": 0, "queued": 2, "action": 0, "done": 0, "paused": 1}
    assert _counts(w.platform_facets) == {"instagram": 3} and w.status_facets.total() == 3
    before = dict(w.model.facet_counts)
    w.model.recount()
    assert dict(w.model.facet_counts) == before, "the running counts equal a full recount"


def test_complete_incomplete_keeps_the_first_login_gate(win, monkeypatch):
    """补齐不完整 queues many tasks at once, like 重试失败: an anonymous 抖音 / 小红书 listing waits for the first-login
    choice (v0.13 gate) instead of starting with the 小号; the others are queued for a full scan."""
    from cozone.gui import mw_subscriptions as MS

    w = win
    ig = _add(w, "instagram", 1, DONE, total=3, ok=3, incomplete=True)
    dy = _add(w, "douyin", 2, DONE, total=3, ok=3, incomplete=True)
    _settle(w)
    w._gates()["douyin"] = {"tasks": set(), "subs": [], "at": time.time()}     # a first 抖音 login: its choice waits
    monkeypatch.setattr(type(w), "_login_in_use", lambda self, p: p == "douyin")
    monkeypatch.setattr(type(w), "_gate_notice", lambda self, p, got=None: None)
    monkeypatch.setattr(type(w), "_confirm", lambda self, title, text, ok, danger=False: True)
    assert w._complete_incomplete() == 2
    assert ig.status == QUEUED and ig.interrupted       # (v0.17: a full scan through the scheduler)
    assert dy.status == PAUSED and dy.message in MS.GATE_WAIT_NOTES, (dy.status, dy.message)
    assert dy.id in w._gates()["douyin"]["tasks"], "it joins the gate's tasks (its notice counts it)"
    assert w.notices.current.startswith("已重新排队 2 个不完整的任务（完整扫描）；1 个抖音任务等通知栏里的选择")


def test_an_automatic_update_is_not_announced_as_added(win):
    """The hidden-by-filter notice is for tasks someone added: an automatic subscription update that the filter hides
    says nothing (its batch has its own notice)."""
    from cozone.core.scheduler import PRIORITY_AUTO

    w = win
    _add(w, "instagram", 1)
    QApplication.processEvents()
    w._facets_refresh()
    w.platform_facets.pick("instagram")
    w.notify("别的提示", timeout_ms=0)
    w.sched.add(TaskSpec(url=URL["douyin"].format(i=7), platform="douyin", kind="profile", out_dir=w.s.out_dir),
                priority=PRIORITY_AUTO)
    t0 = time.time()
    while time.time() - t0 < 0.6:
        QApplication.processEvents()
        time.sleep(0.02)
    assert w.notices.current == "别的提示", w.notices.current
    assert w.model.rowCount() == 2 and w.proxy.rowCount() == 1


def test_info_column_says_what_the_pill_does_not():
    """信息 (display only): a finished row drops 「不完整：」「完成：」 (the pill says it), a listing still being read
    says so first; st.message itself never changes."""
    from cozone.core.scheduler import TaskState

    m = TM.TaskModel()
    inc = TaskState(spec=TaskSpec(url="https://www.instagram.com/a/", platform="instagram", kind="profile",
                                  out_dir="x"))
    inc.status, inc.incomplete, inc.total, inc.ok = DONE, True, 42, 12
    inc.message = "不完整：完成：新下载 12，已存在 30"
    run = TaskState(spec=TaskSpec(url="https://www.instagram.com/b/", platform="instagram", kind="profile",
                                  out_dir="x"))
    run.status, run.total, run.ok, run.cur_name = RUNNING, 40, 20, "20251030_a.jpg"
    m.upsert(inc)
    m.upsert(run)
    assert m.data(m.index(0, TM.COL_INFO)) == "新下载 12，已存在 30"
    assert inc.message == "不完整：完成：新下载 12，已存在 30", "display only"
    assert m.data(m.index(1, TM.COL_INFO)).startswith("列表读取中 · 20251030_a.jpg")
    assert TM.LISTING_NOTE not in TM.info_text(inc)


def test_a_platform_state_change_shows_at_once(win, monkeypatch):
    """_facets_refresh (the main window calls it when a platform is paused / resumed or a cooldown / rest begins)
    reads the platforms' states afresh: the badge and the queued rows' wait texts change at once, not a second later."""
    w = win
    q = _add(w, "instagram", 1)
    QApplication.processEvents()
    states: dict = {}
    monkeypatch.setattr(type(w.sched), "platform_states", lambda self, *a, **k: dict(states))
    w._update_status()                                  # (the states of this moment are cached for a while)
    assert w.platform_facets.facet("instagram").badge == "" and q.id not in w.model.waits
    until = time.time() + 1800
    states["instagram"] = ("cooldown", until)
    w._facets_refresh()
    assert w.platform_facets.facet("instagram").badge == "限流"
    assert w.model.waits.get(q.id) == f"冷却至 {TD.clock_text(until)}"


def test_a_scheduler_note_gives_way_to_the_wait_text_a_row_s_own_reason_stays(win):
    """The scheduler's countdown on a queued row (「平台限流，等待 120 秒」) shows as the wait text (「冷却至 14:32」);
    a row's own message (a retry's reason) is left as it is."""
    w = win
    noted = _add(w, "instagram", 1)
    own = _add(w, "instagram", 2)
    QApplication.processEvents()
    until = time.time() + 1800
    noted.message, own.message = "平台限流，等待 120 秒", "网络错误，30 秒后自动重试"
    w._refresh_waits({"instagram": ("cooldown", until)})
    assert w.model.waits.get(noted.id) == f"冷却至 {TD.clock_text(until)}"
    assert own.id not in w.model.waits
    assert w.model.data(w.model.index(w.model._index[own.id], TM.COL_INFO)) == "网络错误，30 秒后自动重试"


def test_a_platform_whose_tasks_need_a_login_says_so_on_its_chip(win):
    """需登录 badge: also for a finished task whose login stopped working half-way (DONE with a login problem)."""
    w = win
    _add(w, "instagram", 1, DONE, total=3, ok=2, error_kind=NEED_LOGIN)
    _add(w, "douyin", 2, DONE, total=1, ok=1)
    _settle(w)
    f = w.platform_facets.facet("instagram")
    assert f.badge == "需登录" and "1 个任务需要登录或验证" in f.tooltip, (f.badge, f.tooltip)
    assert w.platform_facets.facet("douyin").badge == ""


def test_the_chip_menu_acts_on_its_own_platform_only(win, monkeypatch):
    """重试失败（Instagram 1） / 清除已完成（Instagram 1） in the 平台 chip's menu leave the other platforms alone."""
    w = win
    monkeypatch.setattr(type(w), "_gate_retry_note", lambda self, t: "")
    ig_failed = _add(w, "instagram", 1, FAILED)
    dy_failed = _add(w, "douyin", 2, FAILED)
    ig_done = _add(w, "instagram", 3, DONE, total=1, ok=1)
    dy_done = _add(w, "douyin", 4, DONE, total=1, ok=1)
    _settle(w)
    monkeypatch.setattr(MT, "QMenu", _Menu)
    w._platform_chip_menu("instagram", w.mapToGlobal(w.rect().center()))
    acts = {x.text(): x for x in _Menu.last.actions() if not x.isSeparator()}
    acts["重试失败（Instagram 1）"].trigger()
    assert ig_failed.status == QUEUED and dy_failed.status == FAILED
    acts["清除已完成（Instagram 1）"].trigger()
    assert ig_done.id not in w.sched.tasks and dy_done.id in w.sched.tasks
