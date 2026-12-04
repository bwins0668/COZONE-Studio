"""v0.17 contract C8, the GUI seams (offscreen in the pytest process): what the four groups build on.

* ``SelfCheckMixin`` owns ``_selfcheck_startup`` / ``_on_sched_health`` / ``_write_failed`` / ``_write_ok`` (v0.18:
  and ``_waits_unread``) and nobody else defines them; no name at all is defined twice among ``MainWindow``'s class
  body and its mixins;
* ``Scheduler.on_health`` -> ``Bridge.health`` -> ``_on_sched_health`` on the GUI thread; the start-up hooks run in
  the order self check, safety, bulk, filter chips; old logs are pruned on a thread (start-up and the daily tick);
* 开始下载 on Ctrl+Return and Ctrl+Enter (the keypad), the link box grows to 7 lines, ``LinkInput.files_dropped``
  reaches ``_dropped_files``; the exact bulk input receipt signature and legacy positional text/path calls;
* the task list comes back through ``durable.read_json``: from the backup the queue is paused whatever started the
  program, a file held by another program is neither set aside nor written, a damaged one without a backup keeps
  v0.16's words; a failed write keeps the dirty flags, tells ``_write_failed`` and waits 3 s, 30 s, 60 s; a
  platform pause that settings.json could not take is told the same way and written at the next chance;
* the toolbar's overflow button is 24 px wide (``theme.toolbar_ext_style``), the application style untouched; the
  five buttons with a glyph and a label go through ``icons.icon_button``.

The two tests named ``test_stub_...`` pin what a stub does as delivered; the group that fills the stub in rewrites
them.  Everything else here is the contract: names, signatures, who owns what, the wiring and the seams' behaviour.
"""
from __future__ import annotations

import importlib.util
import inspect
import json
import os
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QAction
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMainWindow, QToolBar, QToolButton

from cozone.core import durable, task_state
from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.scheduler import DONE, QUEUED, RUNNING, TaskState
from cozone.core.settings import Settings, app_dir, tasks_file
from cozone.gui import bulk_input as BI
from cozone.gui import icons as I
from cozone.gui import main_window as mw
from cozone.gui import mw_bulk as MB
from cozone.gui import mw_health as MH
from cozone.gui import mw_input as MI
from cozone.gui import mw_layout as ML
from cozone.gui import mw_selfcheck as SC
from cozone.gui import mw_tasks as MT
from cozone.gui import theme as T
from cozone.gui.main_window import MainWindow
from cozone.gui.mw_tray import TRAY_START_HINT
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

_spec = importlib.util.spec_from_file_location("fault_inject", Path(__file__).parent / "tools" / "fault_inject.py")
FI = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(FI)

HOOKS = ("_selfcheck_startup", "_on_sched_health", "_write_failed", "_write_ok",
         "_waits_unread")                   # (v0.18, contract C7)
OLD_ROOT = "E:\\old_root"
IG = "https://www.instagram.com/nasa/"
TT = "https://www.tiktok.com/@scout2015"
XP = "https://x.com/nasa/status/1850000000000000001"


@pytest.fixture(autouse=True)
def _bt_gate_closed():
    """v0.44: the BT refusal asserted here is the gate-closed behaviour; the default gate is open now."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(False)
    yield
    bt_policy.override_bt_enabled(None)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch):
    monkeypatch.setattr(durable, "_sleep", lambda s: None)       # (a held file is not waited for in real time)


@pytest.fixture
def tray_stub(monkeypatch):
    """The tray is 'available'; its balloons are recorded instead of shown."""
    shown: list = []
    monkeypatch.setattr(MainWindow, "_tray_available", staticmethod(lambda: True))
    monkeypatch.setattr(MainWindow, "_tray_message",
                        lambda self, title, text, force=False: shown.append((title, text)))
    yield shown
    QApplication.instance().setQuitOnLastWindowClosed(True)


@pytest.fixture
def make_window(fresh_appdata, og_tmp):
    made: list[MainWindow] = []

    def settings(**kw) -> Settings:
        s = Settings.load()
        s.out_dir = str(og_tmp / "dl")
        s.restore_tasks = True
        s.check_updates = False
        s.max_tasks = 0                      # nothing may start by itself
        s.load_errors = []
        for k, v in kw.items():
            setattr(s, k, v)
        return s

    def make(s: Settings | None = None, **kw) -> MainWindow:
        w = MainWindow(s or settings(), **kw)
        made.append(w)
        return w

    make.settings = settings
    yield make
    for w in made:
        w._shutdown()
        w.hide()


def _spin(cond, timeout=3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return bool(cond())


def _three() -> list[TaskState]:
    return [TaskState(TaskSpec(url=IG, platform="instagram", kind="profile", out_dir=OLD_ROOT), status=QUEUED),
            TaskState(TaskSpec(url=TT, platform="tiktok", kind="profile", out_dir=OLD_ROOT), status=RUNNING, ok=3),
            TaskState(TaskSpec(url=XP, platform="x", kind="single", out_dir=OLD_ROOT), status=DONE, ok=1, total=1)]


def _dump(states) -> str:
    return json.dumps([st.to_dict() for st in states], ensure_ascii=False)


def _backup(states, age_s: float = 1800.0) -> tuple[Path, float]:
    """tasks.json.bak with ``states``, written ``age_s`` seconds ago."""
    bak = durable.bak_path(tasks_file())
    bak.parent.mkdir(parents=True, exist_ok=True)
    bak.write_text(_dump(states), "utf-8")
    at = time.time() - age_s
    os.utime(bak, (at, at))
    return bak, at


# ====================================================================== the mixin and who owns what
def test_selfcheck_hooks_live_only_in_their_mixin():
    assert MainWindow.__bases__[-2:] == (SC.SelfCheckMixin, QMainWindow), "SelfCheckMixin right before QMainWindow"
    for name in HOOKS:
        defined = [k.__name__ for k in MainWindow.__mro__ if name in vars(k)]
        assert defined == ["SelfCheckMixin"], (name, defined)
        assert getattr(MainWindow, name) is getattr(SC.SelfCheckMixin, name), name
    params = {n: list(inspect.signature(getattr(SC.SelfCheckMixin, n)).parameters) for n in HOOKS}
    assert params == {"_selfcheck_startup": ["self"], "_on_sched_health": ["self", "state", "text"],
                      "_write_failed": ["self", "what", "exc"], "_write_ok": ["self", "what"],
                      "_waits_unread": ["self", "source"]}
    assert SC.HEALTH_STATES == S.HEALTH_STATES == ("loop_error", "ok")
    assert SC.WRITE_KINDS == ("tasks", "settings")


def test_stub_selfcheck_hooks_only_log():
    """G3 filled the hooks in: on a bare mixin (no notice bar) they only log and never raise; with one they tell
    the third tasks.json failure in a row (and take it back at the next success) and the loop's trouble."""
    stub = SC.SelfCheckMixin()
    assert stub._selfcheck_startup() is None and stub._on_sched_health("loop_error", "RuntimeError: x") is None
    assert stub._on_sched_health("ok", "") is None
    assert stub._write_failed("tasks", PermissionError(13, "拒绝访问")) is None and stub._write_ok("tasks") is None

    class Bar:
        def __init__(self):
            self.dropped: list = []

        def drop(self, key):
            self.dropped.append(key)
            return True

    class Told(SC.SelfCheckMixin):
        def __init__(self):
            self.told: list = []
            self.notices = Bar()

        def notify(self, text, title="", level="info", timeout_ms=0, key="", actions=None, **_kw):
            self.told.append((key, text, level, timeout_ms))

    w = Told()
    for _ in range(2):
        w._write_failed("tasks", PermissionError(13, "拒绝访问"))
    assert w.told == []
    w._write_failed("tasks", PermissionError(13, "拒绝访问"))
    assert [t[0] for t in w.told] == [SC.TASKS_WRITE_KEY] and w.told[0][3] == 0
    assert w.told[0][1] == "任务列表无法保存：文件被其他程序占用或没有写入权限"
    w._write_ok("tasks")
    assert w.notices.dropped == [SC.TASKS_WRITE_KEY]
    w._on_sched_health("loop_error", "RuntimeError: 测试")
    assert w.told[-1][0] == SC.LOOP_KEY and "RuntimeError: 测试" in w.told[-1][1] and "scheduler.log" in w.told[-1][1]
    w._on_sched_health("ok", "")
    assert w.notices.dropped[-1] == SC.LOOP_KEY


def test_no_name_is_defined_twice_in_the_window_and_its_mixins():
    """A name in MainWindow's class body hides every mixin's; one in an earlier mixin hides a later mixin's (v0.16:
    TasksMixin._confirm hid SubscriptionsMixin._confirm, whose two callers then raised TypeError)."""
    parts = [k for k in MainWindow.__mro__ if k.__module__.startswith("cozone")]
    assert parts[0] is MainWindow and len(parts) >= 11 and SC.SelfCheckMixin in parts, [k.__name__ for k in parts]
    seen: dict[str, list] = {}
    for k in parts:
        for name in vars(k):
            if not (name.startswith("__") and name.endswith("__")) and name != "staticMetaObject":
                seen.setdefault(name, []).append(k)

    def _delegates(fn, name):
        # A cooperative override calls super().<name>; a hiding override does not (v0.16 _confirm bug).
        try:
            return f"super().{name}" in inspect.getsource(fn)
        except (OSError, TypeError):
            return False

    twice = {}
    for name, owners in seen.items():
        if len(owners) < 2:
            continue
        fns = [vars(k)[name] for k in owners]
        # Every owner but the last in the MRO must delegate, else it silently hides the later ones.
        if all(inspect.isfunction(f) for f in fns) and all(_delegates(f, name) for f in fns[:-1]):
            continue
        twice[name] = [k.__name__ for k in owners]
    assert twice == {}, twice


def test_only_the_input_mixin_may_take_key_presses_of_the_window():
    """The window's keyPressEvent belongs to InputMixin alone (the table's keys are shortcuts on the table)."""
    owners = [k.__name__ for k in MainWindow.__mro__ if k.__module__.startswith("cozone")
              and "keyPressEvent" in vars(k)]
    assert owners in ([], ["InputMixin"]), owners


# ====================================================================== wiring
def test_scheduler_health_reaches_the_window_on_the_gui_thread(make_window, monkeypatch):
    seen: list = []
    monkeypatch.setattr(SC.SelfCheckMixin, "_on_sched_health", lambda self, state, text: seen.append(
        (state, text, threading.current_thread() is threading.main_thread())))
    sigs = {m.name().data().decode(): m for i in range(mw._Bridge.staticMetaObject.methodCount())
            for m in [mw._Bridge.staticMetaObject.method(i)]}
    assert [bytes(t).decode() for t in sigs["health"].parameterTypes()] == ["QString", "QString"]
    w = make_window()
    t = threading.Thread(target=lambda: w.sched.on_health("loop_error", "RuntimeError: 测试"))
    t.start()
    t.join()
    assert seen == [], "queued: never called on the scheduler's thread"
    assert _spin(lambda: seen)
    assert seen == [("loop_error", "RuntimeError: 测试", True)]
    w.sched.on_health("ok", "")
    assert _spin(lambda: len(seen) == 2) and seen[1] == ("ok", "", True)


def test_startup_hooks_order_and_a_failing_self_check(fresh_appdata, og_tmp, make_window, monkeypatch):
    for _ in range(3):
        QApplication.processEvents()            # (windows of earlier tests run their own hooks first)
    calls: list = []

    def boom(self):
        calls.append((self, "selfcheck"))
        raise RuntimeError("测试")

    monkeypatch.setattr(SC.SelfCheckMixin, "_selfcheck_startup", boom)
    monkeypatch.setattr(MainWindow, "_safety_startup", lambda self: calls.append((self, "safety")))
    monkeypatch.setattr(MainWindow, "_bulk_startup", lambda self: calls.append((self, "bulk")))
    monkeypatch.setattr(MainWindow, "_facets_refresh", lambda self: calls.append((self, "facets")))
    w = make_window()
    assert calls == [], "the hooks wait for the event loop"
    for _ in range(3):
        QApplication.processEvents()
    assert [c for who, c in calls if who is w] == ["selfcheck", "safety", "bulk", "facets"]


def test_old_logs_are_pruned_on_a_thread_at_start_and_by_the_daily_tick(make_window, monkeypatch):
    started: list = []
    ran: list = []
    real = task_state.prune_logs_async

    def spy(days: int = 14):
        t = real(days)
        started.append(t)
        return t

    monkeypatch.setattr(task_state, "prune_logs", lambda days=14: ran.append(threading.current_thread()))
    monkeypatch.setattr(task_state, "prune_logs_async", spy)
    w = make_window()
    assert len(started) == 1 and w._prune_thread is started[0] and isinstance(started[0], threading.Thread)
    started[0].join(5)
    assert len(ran) == 1 and ran[0] is not threading.main_thread(), "never on the GUI thread"
    monkeypatch.setattr(w, "_start_update_check", lambda: None)
    now = time.time()
    w._daily_at = now - MH.DAILY_SECONDS - 1
    assert w._daily_tick(now) is True
    assert len(started) == 2 and w._prune_thread is started[1]
    started[1].join(5)
    assert len(ran) == 2 and ran[1] is not threading.main_thread()
    assert w._daily_tick(now + 60) is False and len(started) == 2


# ====================================================================== the link box
def test_start_download_on_the_main_enter_and_the_keypad_enter(make_window, monkeypatch):
    hits: list = []
    monkeypatch.setattr(MI.InputMixin, "_add_tasks", lambda self: hits.append(1))
    w = make_window()
    assert ML.GO_SHORTCUTS == ("Ctrl+Return", "Ctrl+Enter")
    assert [k.toString() for k in w.input_shortcut.shortcuts()] == list(ML.GO_SHORTCUTS)
    assert isinstance(w.input_shortcut, QAction) and w.input_shortcut in w.actions()
    w.input_shortcut.trigger()
    assert hits == [1]
    w.show()
    w.activateWindow()
    w.input.setFocus()
    if not _spin(lambda: QApplication.activeWindow() is w, 2.0):
        pytest.skip("this platform does not activate windows: the two key sequences are checked above")
    QTest.keyClick(w.input, Qt.Key_Return, Qt.ControlModifier)
    assert len(hits) == 2, "Ctrl + the main Enter key"
    QTest.keyClick(w.input, Qt.Key_Enter, Qt.ControlModifier | Qt.KeypadModifier)
    assert len(hits) == 3, "Ctrl + the keypad's Enter"
    QTest.keyClick(w.input, Qt.Key_Return)
    assert len(hits) == 3 and w.input.toPlainText() == "\n", "Enter alone is a new line, never a start"


def test_link_box_grows_to_seven_lines(make_window):
    w = make_window()
    assert ML.INPUT_MAX_LINES == 7
    w.resize(1000, 640)
    w.show()
    QApplication.processEvents()
    line = w.input.fontMetrics().lineSpacing()
    w.input.setPlainText("\n".join(f"https://x.com/nasa/status/{i}" for i in range(7)))
    QApplication.processEvents()
    assert w.input.height() == ML.INPUT_MIN_H + 6 * line
    w.input.setPlainText("\n".join(f"https://x.com/nasa/status/{i}" for i in range(30)))
    QApplication.processEvents()
    assert w.input.height() == ML.INPUT_MIN_H + 6 * line, "seven lines at most, then it scrolls"
    w.input.clear()
    QApplication.processEvents()
    assert w.input.height() == ML.INPUT_MIN_H


def test_dropped_files_signal_reaches_the_input_mixin(make_window, monkeypatch):
    assert BI.LinkInput.staticMetaObject.indexOfSignal("files_dropped(QVariantList)") >= 0
    got: list = []
    monkeypatch.setattr(MI.InputMixin, "_dropped_files", lambda self, paths: got.append(list(paths)))
    w = make_window()
    w.input.files_dropped.emit(["D:\\a\\links.txt", "D:\\a\\ubuntu.torrent"])
    assert got == [["D:\\a\\links.txt", "D:\\a\\ubuntu.torrent"]]


def test_stub_dropped_files_reads_lists_and_refuses_torrents_and_the_rest(make_window, monkeypatch, og_tmp):
    """TXT/CSV complete a real paused receipt; torrents are refused (BT removed, v0.26.2), rejected classes keep their seams."""
    assert list(inspect.signature(MI.InputMixin._dropped_files).parameters) == ["self", "paths"]
    w = make_window()
    w.s.use_system_proxy = False
    receipts = []
    w._input_controller_obj().receipt_ready.connect(receipts.append)
    calls: list = []
    monkeypatch.setattr(w, "_import_torrents", lambda paths: calls.append(list(paths)) or (1, 0, []))
    links = og_tmp / "links.txt"
    links.write_text(IG + "\n" + XP + "\n", "utf-8")
    original = links.read_bytes()
    w._dropped_files([str(og_tmp / "ubuntu.TORRENT")])
    assert calls == [] and w.notices.current == MI.BT_REMOVED_HINT  # BT removed: refused, never read or imported
    w._dropped_files([str(links)])
    assert _spin(lambda: receipts and w._bulk_dialog._import_worker is None)
    assert calls == [] and w.input.toPlainText() == ''
    assert receipts[-1].counts['accepted'] == 2 and len(receipts[-1].batch_ids) == 1
    assert w._bulk_store.get_batch(receipts[-1].batch_ids[0])['status'] == 'paused'
    assert links.read_bytes() == original and not w._bulk_dispatcher.task_ids
    w._dropped_files([str(og_tmp)])
    assert w.notices.current == MI.FILE_KINDS_ONLY == "只能拖入网页链接、.txt、.csv、.url 或 .webloc 文件"
    big = og_tmp / "big.csv"
    big.write_text("\n".join(f"https://www.instagram.com/u{i}/" for i in range(300)), "utf-8")
    original = big.read_bytes()
    before = len(receipts)
    w._dropped_files([str(big)])
    assert _spin(lambda: len(receipts) > before and w._bulk_dialog._import_worker is None)
    assert receipts[-1].counts['accepted'] == 300 and len(receipts[-1].batch_ids) == 1
    assert w._bulk_store.get_batch(receipts[-1].batch_ids[0])['status'] == 'paused'
    assert big.read_bytes() == original and w.input.toPlainText() == '' and not w._bulk_dispatcher.task_ids
    w._dropped_files([])
    assert calls == []


# ====================================================================== the bulk hooks
class _FakeBulkDialog:
    def __init__(self):
        self.ok = True
        self.texts: list = []
        self.files: list = []
        self.requests: list = []

    def import_text(self, text, label="粘贴链接", *, start_when_ready=False, intent_id=None):
        self.texts.append(text)
        self.requests.append((text, start_when_ready, intent_id))
        return self.ok

    def import_file(self, path):
        self.files.append(path)
        return self.ok


def test_bulk_hooks(make_window, monkeypatch, og_tmp):
    add = inspect.signature(MB.BulkMixin._bulk_add_text)
    assert list(add.parameters) == ['self', 'text', 'force', 'start_when_ready', 'intent_id', 'source_text', 'remaining_text']
    for name in ('self', 'text'):
        assert add.parameters[name].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        assert add.parameters[name].default is inspect.Parameter.empty
    for name, default in (('force', False), ('start_when_ready', False), ('intent_id', None),
                          ('source_text', None), ('remaining_text', '')):
        assert add.parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
        assert add.parameters[name].default == default
        assert type(add.parameters[name].default) is type(default)
    assert add.bind(None, 'legacy').arguments == {'self': None, 'text': 'legacy'}
    with pytest.raises(TypeError):
        add.bind(None, 'legacy', True)  # force has always been keyword-only
    assert list(inspect.signature(MB.BulkMixin._bulk_import_file).parameters) == ["self", "path"]
    w = make_window()
    dlg = _FakeBulkDialog()
    monkeypatch.setattr(w, "_open_bulk", lambda: dlg)
    few = "https://x.com/a\nhttps://x.com/b"
    w.input.setPlainText(few)
    assert w._bulk_add_text(few) is False and dlg.texts == [], "a few lines are not the bulk path's"
    # the caller decided by its count of links: the line rule is not asked
    assert w._bulk_add_text(few, force=True) is True and dlg.texts == [few] and w.input.toPlainText() == few
    assert dlg.requests == [(few, False, None)]
    w._bulk_receipt_ready(dict(receipt_id='fake-receipt', intent_id=None, state='complete',
                               detail_state='complete', accepted=2, start_requested=False))
    assert w.input.toPlainText() == ''  # real completion semantics, not the fake request's bool
    source = few + '\nhttps://unknown.fixture/post'
    w.input.setPlainText(source)
    assert w._bulk_add_text(few, force=True, start_when_ready=True, intent_id='caller',
                            source_text=source, remaining_text='https://unknown.fixture/post') is True
    assert dlg.requests[-1] == (few, True, 'caller') and w.input.toPlainText() == source
    assert w._bulk_pending_input == source and w._bulk_pending_remaining == 'https://unknown.fixture/post'
    dlg.ok = False                                           # (another import is running: the links stay in the box)
    w.input.setPlainText(few)
    assert w._bulk_add_text(few, force=True) is True and w.input.toPlainText() == few
    many = "\n".join(f"https://x.com/u/status/{i}" for i in range(MB.BULK_THRESHOLD + 1))
    dlg.ok = True
    assert w._bulk_add_text(many) is True and dlg.texts[-1] == many, "as before without force"
    # a file goes to the bulk manager's import
    path = str(og_tmp / "links.txt")
    assert w._bulk_import_file(path) is True and dlg.files == [path]
    dlg.ok = False
    assert w._bulk_import_file(path) is False
    monkeypatch.setattr(w, "_open_bulk", lambda: None)       # (no bulk queue)
    assert w._bulk_import_file(path) is False


# ====================================================================== tasks.json: where the list comes from
@pytest.mark.parametrize("kw", [{}, {"start_in_tray": True}, {"resume_restored": True},
                                {"start_in_tray": True, "resume_restored": True}],
                         ids=["visible", "tray", "takeover", "tray+takeover"])
def test_tasks_from_the_backup_always_pause_the_queue(make_window, tray_stub, monkeypatch, kw):
    spawned: list = []
    monkeypatch.setattr(S, "spawn_worker", lambda *a, **k: spawned.append(a) or (_ for _ in ()).throw(
        RuntimeError("no worker may start")))
    states = _three()
    bak, at = _backup(states)
    f = tasks_file()
    f.write_bytes(b"\x00" * 300)                             # (what a power cut leaves)
    w = make_window(make_window.settings(max_tasks=3), **kw)
    text = MT.restore_bak_text(3, at)
    assert len(w.sched.tasks) == 3 and w.sched.paused, "from the backup: paused whatever started the program"
    assert w.pause_act.text() == "继续队列"
    assert w.notices.current == text and w.notices.action_labels == ["继续队列"]
    assert "的备份恢复 3 个任务；备份之后完成的任务可能会再下一次，确认后点「继续队列」" in text
    assert time.strftime("%H:%M", time.localtime(at)) in text
    assert w.notices.sticky == text and MT.RESTORE_BAK_KEY.startswith("local:")
    assert not f.exists() and f.with_name("tasks.json.bad").exists(), "the damaged file is kept"
    assert bak.read_text("utf-8") == _dump(states), "the backup itself is not touched"
    assert not w._tasks_readonly
    if kw.get("start_in_tray"):
        assert w.unattended and w.start_hidden and tray_stub == []
        w.show_initial()
        assert tray_stub == [("COZONE", text + "\n" + TRAY_START_HINT)], "one balloon with the start hint"
    assert not _spin(lambda: bool(spawned), 0.8), "nothing starts before 继续队列"
    assert all(t.status == QUEUED for t in w.sched.tasks.values() if t.spec.url in (IG, TT))
    # 「继续队列」 on the notice: the queue goes on, the notice is over
    w.s.max_tasks = 0                                        # (still nothing may start in this test)
    assert w.notices.trigger_action(0)
    assert not w.sched.paused and w.pause_act.text() == "暂停队列"
    assert w.notices.sticky != text and w.notices.current != text


def test_backup_notice_names_the_day_of_an_older_backup():
    now = time.mktime((2026, 11, 12, 9, 30, 0, 0, 0, -1))
    same_day = time.mktime((2026, 11, 12, 4, 10, 0, 0, 0, -1))
    other_day = time.mktime((2026, 11, 9, 4, 10, 0, 0, 0, -1))
    assert MT.restore_bak_text(5, same_day, now) == (
        "已从 04:10 的备份恢复 5 个任务；备份之后完成的任务可能会再下一次，确认后点「继续队列」")
    assert MT.restore_bak_text(5, other_day, now).startswith("已从 11-09 04:10 的备份恢复 5 个任务；")
    assert MT.restore_bak_text(2, None, now).startswith("已从备份恢复 2 个任务；")


def test_a_missing_task_list_with_a_backup_comes_back_paused_too(make_window):
    bak, at = _backup(_three()[:2])
    assert not tasks_file().exists()
    w = make_window()
    assert len(w.sched.tasks) == 2 and w.sched.paused
    assert w.notices.current == MT.restore_bak_text(2, at)
    assert not tasks_file().with_name("tasks.json.bad").exists(), "nothing was damaged: nothing is set aside"


def test_a_damaged_task_list_without_a_backup_keeps_the_v016_words(make_window):
    f = tasks_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("[{broken", "utf-8")
    w = make_window()
    assert len(w.sched.tasks) == 0 and not f.exists() and f.with_name("tasks.json.bad").exists()
    assert w.statusBar().currentMessage() == "任务列表文件损坏，已另存为 tasks.json.bad 并清空"
    assert MT.TASKS_DAMAGED.format(name="tasks.json.bad") == w.statusBar().currentMessage()
    assert not w.sched.paused and not w._tasks_readonly
    # the next damaged file never overwrites the first one that was kept: the notice names where it went
    f.write_text("{\"not\": \"a list\"}", "utf-8")
    w2 = make_window()
    kept = sorted(p.name for p in f.parent.glob("tasks.json.bad*"))
    assert len(kept) == 2 and kept[0] == "tasks.json.bad" and kept[1].startswith("tasks.json.bad-"), kept
    assert w2.statusBar().currentMessage() == MT.TASKS_DAMAGED.format(name=kept[1])
    assert f.with_name("tasks.json.bad").read_text("utf-8") == "[{broken"


def test_a_damaged_task_list_with_an_empty_backup_starts_empty(make_window):
    _backup([])
    f = tasks_file()
    f.write_bytes(b"\xff\xfe\x00junk")
    w = make_window()
    assert len(w.sched.tasks) == 0 and not w.sched.paused
    assert w.statusBar().currentMessage() == MT.TASKS_DAMAGED.format(name="tasks.json.bad")


def test_a_task_list_held_by_another_program_is_left_alone(make_window, monkeypatch):
    f = tasks_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    text = _dump(_three())
    f.write_text(text, "utf-8")
    _backup(_three()[:1])                                    # (even a readable backup is not used: nothing is damaged)
    with FI.hold_open(f, share_read=False, share_write=False):
        w = make_window()
        assert w._tasks_readonly is True and len(w.sched.tasks) == 0 and not w.sched.paused
        assert w.notices.current == MT.TASKS_LOCKED == (
            "任务列表文件被其他程序占用，本次不会覆盖它；关闭占用它的程序后重启 COZONE")
        assert w.notices.sticky == MT.TASKS_LOCKED and MT.TASKS_LOCKED_KEY.startswith("local:")
        assert not list(f.parent.glob("tasks.json.bad*")), "held is not damaged: nothing is set aside"
    # the holder is gone, but this run still never writes the file
    writes: list = []
    real = durable.atomic_write_text
    w.sched.add(TaskSpec(url=XP, platform="x", kind="single", out_dir=w.s.out_dir))
    QApplication.processEvents()
    monkeypatch.setattr(MT.durable, "atomic_write_text",
                        lambda path, t, **kw: writes.append(str(path)) or real(path, t, **kw))
    w._tasks_dirty = True
    w._save_tasks()
    w._save_tasks(force=True)
    assert [p for p in writes if p.endswith("tasks.json")] == [] and f.read_text("utf-8") == text


def test_a_held_task_list_is_said_in_the_start_balloon_of_a_hidden_start(make_window, tray_stub):
    f = tasks_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(_dump(_three()), "utf-8")
    with FI.hold_open(f, share_read=False, share_write=False):
        w = make_window(start_in_tray=True)
    assert w.start_hidden and w._tasks_readonly and tray_stub == []
    w.show_initial()
    assert tray_stub == [("COZONE", MT.TASKS_LOCKED + "\n" + TRAY_START_HINT)]


# ====================================================================== tasks.json: a write that fails
def test_a_failed_save_keeps_the_dirty_flags_backs_off_and_recovers(make_window, monkeypatch):
    told: list = []
    monkeypatch.setattr(SC.SelfCheckMixin, "_write_failed",
                        lambda self, what, exc: told.append(("failed", what, type(exc).__name__)))
    monkeypatch.setattr(SC.SelfCheckMixin, "_write_ok", lambda self, what: told.append(("ok", what)))
    w = make_window()
    w._set_paused(True)
    w.sched.add(TaskSpec(url=IG, platform="instagram", kind="profile", out_dir=w.s.out_dir))
    QApplication.processEvents()
    calls: list = []                                         # the writes of tasks.json: (name, keyword arguments)
    real = durable.atomic_write_text

    def spy(path, text, **kw):
        if Path(path).name == "tasks.json":
            calls.append((Path(path).name, kw))
        return real(path, text, **kw)

    monkeypatch.setattr(MT.durable, "atomic_write_text", spy)
    w._save_tasks(force=True)
    f = tasks_file()
    first = f.read_text("utf-8")
    assert calls == [("tasks.json", {"keep_bak": 600})] and MT.TASKS_KEEP_BAK_S == 600
    assert told == [("ok", "tasks")] and w._save_fails == 0
    assert MT.SAVE_BACKOFF_S == (3.0, 30.0, 60.0)
    told.clear()
    w.sched.add(TaskSpec(url=TT, platform="tiktok", kind="profile", out_dir=w.s.out_dir))
    QApplication.processEvents()
    assert w._tasks_dirty
    with FI.hold_open(f):                                    # readable, but it cannot be replaced
        waits = []
        for n in (1, 2, 3, 4):
            w._progress_dirty = True
            t0 = time.monotonic()
            w._save_tasks()
            assert told[-1] == ("failed", "tasks", "PermissionError") and len(told) == n
            assert w._tasks_dirty and w._progress_dirty, "what was not saved is still to be saved"
            assert w._save_fails == n
            waits.append(round(w._save_retry_at - t0))
            tried = len(calls)
            w._save_tasks()                                  # the timer ticks again before the wait is over
            QApplication.processEvents()
            assert len(calls) == tried and len(told) == n, "no try while it waits"
            w._save_retry_at = 0.0                           # (the wait is over)
        assert waits == [3, 30, 60, 60]
        # the exit's forced save does not wait
        w._save_retry_at = time.monotonic() + 60
        tried = len(calls)
        w._save_tasks(force=True)
        assert len(calls) == tried + 1 and told[-1][0] == "failed" and w._save_fails == 5
        assert f.read_text("utf-8") == first, "the old file is intact"
    told.clear()
    w._save_tasks()
    assert told == [], "still waiting after the last failure"
    w._save_retry_at = 0.0
    w._save_tasks()
    assert told == [("ok", "tasks")] and w._save_fails == 0 and w._save_retry_at == 0.0
    assert not w._tasks_dirty and TT in f.read_text("utf-8")
    assert durable.bak_path(f).read_text("utf-8") == first, "the backup holds the last good list"


def test_a_list_that_is_what_the_file_holds_again_ends_the_failure(make_window, monkeypatch):
    told: list = []
    monkeypatch.setattr(SC.SelfCheckMixin, "_write_failed", lambda self, what, exc: told.append("failed"))
    monkeypatch.setattr(SC.SelfCheckMixin, "_write_ok", lambda self, what: told.append("ok"))
    w = make_window()
    w._set_paused(True)
    w.sched.add(TaskSpec(url=IG, platform="instagram", kind="profile", out_dir=w.s.out_dir))
    QApplication.processEvents()
    w._save_tasks(force=True)
    f = tasks_file()
    st = w.sched.add(TaskSpec(url=TT, platform="tiktok", kind="profile", out_dir=w.s.out_dir))
    QApplication.processEvents()
    told.clear()
    with FI.hold_open(f):
        w._save_tasks()
        assert told == ["failed"] and w._save_fails == 1
        w._forget({st.id})                                   # the list is the saved one again
        w._tasks_dirty = True
        w._save_retry_at = 0.0
        w._save_tasks()
        assert told == ["failed", "ok"] and w._save_fails == 0, "nothing is left to write: the failure is over"


def test_a_hook_that_raises_never_breaks_the_save(make_window, monkeypatch):
    def boom(self, *a):
        raise RuntimeError("测试")

    monkeypatch.setattr(SC.SelfCheckMixin, "_write_failed", boom)
    monkeypatch.setattr(SC.SelfCheckMixin, "_write_ok", boom)
    w = make_window()
    w.sched.add(TaskSpec(url=IG, platform="instagram", kind="profile", out_dir=w.s.out_dir))
    QApplication.processEvents()
    w._save_tasks(force=True)                                # (_write_ok raises: logged, the file is written)
    f = tasks_file()
    assert IG in f.read_text("utf-8")
    w.sched.add(TaskSpec(url=TT, platform="tiktok", kind="profile", out_dir=w.s.out_dir))
    QApplication.processEvents()
    with FI.hold_open(f):
        w._save_tasks()                                      # (_write_failed raises: logged, the wait is set)
    assert w._save_fails == 1 and w._save_retry_at > time.monotonic()


def test_a_platform_pause_that_cannot_be_saved_is_told_and_tried_again(make_window, monkeypatch):
    """settings.json held by another program while a platform is paused: ``_write_failed('settings', exc)``, and the
    pause is written with the next platform state change or at the exit - it must survive a restart."""
    told: list = []
    monkeypatch.setattr(SC.SelfCheckMixin, "_write_failed",
                        lambda self, what, exc: told.append(("failed", what, type(exc).__name__)))
    monkeypatch.setattr(SC.SelfCheckMixin, "_write_ok", lambda self, what: told.append(("ok", what)))
    w = make_window()
    QApplication.processEvents()
    w.s.save()
    f = app_dir() / "settings.json"
    told.clear()
    with FI.hold_open(f):                                    # readable, but it cannot be replaced
        w.sched.pause_platform("douyin")
        assert _spin(lambda: bool(told))
        assert told == [("failed", "settings", "PermissionError")] and w._pauses_unsaved
        assert "douyin" not in Settings.load().paused_platforms
        w.sched.cool_down("x", 600, "测试")                  # the next platform state change tries again
        assert _spin(lambda: len(told) == 2) and told[1][0] == "failed"
    w._save_platform_pauses()                                # (the exit's save, or one more state change)
    assert told[-1] == ("ok", "settings") and not w._pauses_unsaved
    assert set(Settings.load().paused_platforms) == {"douyin"}
    n = len(told)
    w._save_platform_pauses()
    assert len(told) == n, "nothing changed: nothing is written"


# ====================================================================== the toolbar's overflow button
def _plain_toolbar(ext: bool) -> tuple[QMainWindow, QToolBar]:
    win = QMainWindow()
    tb = QToolBar("t")
    win.addToolBar(tb)
    if ext:
        T.toolbar_ext_style(tb)
    for i in range(14):
        tb.addAction(QAction(f"动作{i}", win))
    win.resize(420, 200)
    win.show()
    QApplication.processEvents()
    return win, tb


def test_toolbar_ext_style_makes_the_overflow_button_24_px_wide():
    app = QApplication.instance()
    style, name = app.style(), app.style().name()
    assert app.styleSheet(), "the tests run on the themed application"
    plain, tb0 = _plain_toolbar(False)
    wide, tb1 = _plain_toolbar(True)
    try:
        e0 = tb0.findChild(QToolButton, "qt_toolbar_ext_button")
        e1 = tb1.findChild(QToolButton, "qt_toolbar_ext_button")
        assert e0.isVisible() and e1.isVisible()
        assert e0.width() == 12, "Fusion's own overflow button"
        assert T.TOOLBAR_EXT_EXTENT == 24 and e1.width() == 24
        assert e1.geometry().right() <= tb1.width() - 1, "inside the toolbar, not cut off"
        shown = [b for b in tb1.findChildren(QToolButton) if b.isVisible() and b is not e1]
        assert shown and max(b.geometry().right() for b in shown) < e1.geometry().left(), "no button under it"
        T.toolbar_ext_style(tb1)                             # again: nothing changes
        QApplication.processEvents()
        assert e1.width() == 24
        # the application style is the same object with the same name (qt_helpers compares the name)
        assert app.style() is style and app.style().name() == name
        # a theme switch keeps it
        T.apply("dark")
        QApplication.processEvents()
        assert e1.width() == 24 and e0.width() == 12
    finally:
        T.apply("light")
        for w in (plain, wide):
            w.close()
            w.deleteLater()
        QApplication.processEvents()


def test_main_toolbar_has_the_wide_overflow_button(make_window):
    w = make_window()
    assert w.toolbar.property("ogExtStyle") is True
    w.resize(700, 600)
    w.show()
    QApplication.processEvents()
    ext = w.toolbar.findChild(QToolButton, "qt_toolbar_ext_button")
    if w.toolbar.sizeHint().width() <= w.toolbar.width():
        pytest.skip("the toolbar fits this screen")
    assert ext is not None and ext.isVisible() and ext.width() == 24
    assert ext.geometry().right() <= w.toolbar.width() - 1


# ====================================================================== glyph buttons
def test_the_five_label_buttons_go_through_icon_button(make_window):
    w = make_window()
    buttons = {"粘贴": w.paste_btn, "批量导入…": w.bulk_btn, "开始下载": w.go_btn, "日志": w.log_toggle,
               "打开日志文件夹": w.log_folder_btn}
    for text, b in buttons.items():
        assert b.text() == text and not b.icon().isNull(), text
        size = b.iconSize()
        assert size.height() == 16 and size.width() >= 18, (text, size)
        if I.family() is None:                               # (offscreen without the icon font: the nominal box)
            assert size == I.BUTTON_ICON_BOX, (text, size)
    # the drawer's toggle keeps its box when its glyph changes
    w._set_log_open(True)
    assert w.log_toggle.iconSize().height() == 16 and w.log_toggle.iconSize().width() >= 18
    w._set_log_open(False)
    assert ML.TOOLBAR_GLYPH_ICON == I.BUTTON_ICON_BOX
