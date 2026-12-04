"""v0.17 G3: the damage matrix - settings.json / tasks.json / login_guard.json, each zero-filled, cut in half or
garbled, with and without the backup the product's own writes kept; and the three files held exclusively by another
program at the start.  The files are made with the product's own code first, then a MainWindow starts (offscreen).

* with a backup: the settings (download dir included), the five tasks and the holds come back, with a notice; a task
  list from its backup always pauses the queue (an unattended start too: nothing starts);
* without one: settings are the defaults and the queue is held; a damaged login_guard.json holds Instagram's logged-in
  tasks (never fewer holds than before), and a re-read keeps them;
* held exclusively: nothing is set aside, reset, held or overwritten, and the window says so.
"""
from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import durable
from cozone.core import login_guard as LG
from cozone.core.models import TaskSpec
from cozone.core.scheduler import QUEUED, RUNNING, TaskState
from cozone.core.settings import Settings, app_dir, tasks_file
from cozone.gui import main_window as mw
from cozone.gui import mw_selfcheck as SC
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

_spec = importlib.util.spec_from_file_location("fault_inject", Path(__file__).parent / "tools" / "fault_inject.py")
FI = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(FI)

MODES = FI.DAMAGE_MODES
URLS = [f"https://www.instagram.com/user{i}/" for i in range(5)]


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(durable, "_sleep", lambda s: None)
    LG._state = LG._sig = None
    yield
    LG._state = LG._sig = None


@pytest.fixture
def windows():
    made: list[MainWindow] = []

    def make(**kw) -> MainWindow:
        w = MainWindow(Settings.load(), **kw)
        w.s.check_updates = False                    # (defaults would check for kernel updates a little later)
        made.append(w)
        _spin(lambda: False, 0.3)                    # (the start-up hooks run once the window is up)
        return w

    yield make
    for w in made:
        w.hide()
        w.sched.shutdown()
        if w._indexer is not None:
            w._indexer.stop()


def _spin(cond, timeout=3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return bool(cond())


def _build(og_tmp) -> Path:
    """settings.json, tasks.json and login_guard.json as the product writes them, each saved twice (a backup
    exists): the download dir is og_tmp/mine, five queued Instagram tasks, douyin held then x held."""
    mine = og_tmp / "mine"
    s = Settings()
    s.out_dir, s.restore_tasks, s.check_updates, s.max_tasks = str(mine), True, False, 0
    s.save()
    s.save()
    states = [TaskState(TaskSpec(url=u, platform="instagram", kind="profile", out_dir=str(mine),
                                 cookies={"file": "c.txt"}), status=QUEUED) for u in URLS]
    text = json.dumps([st.to_dict() for st in states], ensure_ascii=False)
    for _ in range(2):
        durable.atomic_write_text(tasks_file(), text, keep_bak=0)
    LG.hold("douyin", "滑块")
    LG.hold("x", "验证")
    LG._state = LG._sig = None
    for name in ("settings.json", "tasks.json", "login_guard.json"):
        assert durable.bak_path(app_dir() / name).exists(), name
    return mine


def _keys(w) -> dict:
    return {e.key: e[2] for e in w.notices.history if getattr(e, "key", "")}


def _actions_of(w, key) -> list:
    """The action labels of the notice ``key`` (shown or waiting underneath)."""
    bar = w.notices
    if getattr(bar, "_sticky_key", "") == key and bar._sticky is not None:
        return [label for label, _cb in bar._sticky[2]]
    for k, (_shown, _level, acts) in getattr(bar, "_held", []):
        if k == key:
            return [label for label, _cb in acts]
    return []


# ====================================================================== settings.json
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("with_bak", [True, False])
def test_damaged_settings(fresh_appdata, og_tmp, windows, mode, with_bak):
    mine = _build(og_tmp)
    f = app_dir() / "settings.json"
    FI.damage(f, mode)
    if not with_bak:
        durable.bak_path(f).unlink()
    w = windows()
    if with_bak:
        assert w.s.out_dir == str(mine) and w.s.load_recovered["source"] == "bak"
        assert SC.SETTINGS_BAK_KEY in _keys(w) and "坏文件另存为 settings.json.bad" in _keys(w)[SC.SETTINGS_BAK_KEY]
        assert json.loads(f.read_text("utf-8"))["out_dir"] == str(mine), "written back at once"
        assert (app_dir() / "settings.json.bad").exists()
    else:
        assert w.s.out_dir != str(mine) and w.s.defaults_only()
        assert w.sched.paused and SC.SETTINGS_LOCKED_KEY in _keys(w)
        assert all(st.status != RUNNING for st in w.sched.tasks.values())


# ====================================================================== tasks.json
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("with_bak", [True, False])
@pytest.mark.parametrize("unattended", [False, True])
def test_damaged_task_list(fresh_appdata, og_tmp, windows, mode, with_bak, unattended):
    _build(og_tmp)
    f = tasks_file()
    FI.damage(f, mode)
    if not with_bak:
        durable.bak_path(f).unlink()
    w = windows(start_in_tray=unattended)
    urls = sorted(st.spec.url for st in w.sched.tasks.values())
    if with_bak:
        assert urls == sorted(URLS)
        assert w.sched.paused, "a task list from its backup always pauses the queue"
        assert all(st.status != RUNNING for st in w.sched.tasks.values())
    else:
        assert urls == []
    assert w.s.out_dir.endswith("mine")


# ====================================================================== login_guard.json
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("with_bak", [True, False])
def test_damaged_guard_holds_the_safe_side(fresh_appdata, og_tmp, windows, mode, with_bak):
    _build(og_tmp)
    f = LG.guard_file()
    FI.damage(f, mode)
    if not with_bak:
        durable.bak_path(f).unlink()
    w = windows()
    held = set(w.sched.held_platforms())
    assert "instagram" in held
    if with_bak:
        assert "douyin" in held, "never fewer holds than the backup had"
    if mode == "truncate":
        assert "douyin" in held, "a key still readable in the damaged file is held"
    assert SC.GUARD_KEY in _keys(w) and "确认并继续" in _keys(w)[SC.GUARD_KEY]
    assert _actions_of(w, SC.GUARD_KEY) == [SC.GUARD_RELEASE]
    added = set(LG.damage_report()["added"])
    # the file was written again at once: a re-read (another process, a restart) holds the same
    LG._state = LG._sig = None
    assert set(LG.all_held()) == held
    # 「确认并继续」 releases what the damage held
    bar = w.notices
    if getattr(bar, "_sticky_key", "") == SC.GUARD_KEY:
        bar._sticky[2][0][1]()
    else:
        next(record[2][0][1] for key, record in bar._held if key == SC.GUARD_KEY)()
    assert set(LG.all_held()) == held - added, "only damage-added precautions are acknowledged"
    if with_bak:
        assert LG.held("douyin")["reason"] == "滑块"


def test_an_anonymous_task_of_a_held_platform_still_runs(fresh_appdata):
    LG.guard_file().parent.mkdir(parents=True, exist_ok=True)
    LG.guard_file().write_bytes(b"\x00" * 40)
    assert LG.blocks("instagram", {"file": "c.txt"}) and not LG.blocks("instagram", {})


# ====================================================================== held exclusively at the start
@pytest.mark.parametrize("name", ["settings.json", "tasks.json", "login_guard.json"])
def test_a_file_held_exclusively_at_the_start_is_left_alone(fresh_appdata, og_tmp, windows, name):
    mine = _build(og_tmp)
    f = app_dir() / name
    before = f.read_bytes()
    with FI.hold_open(f, share_read=False, share_write=False):
        w = windows()
        keys = _keys(w)
        if name == "settings.json":
            assert w.s.read_only and w.s.out_dir == str(mine)          # (the backup was read)
            assert SC.SETTINGS_LOCKED_KEY in keys
            with pytest.raises(OSError):
                w.s.save()
        elif name == "tasks.json":
            assert SC.SETTINGS_LOCKED_KEY not in keys
        else:
            assert SC.GUARD_LOCKED_KEY in keys and SC.GUARD_KEY not in keys
            assert "instagram" in w.sched.held_platforms(), "v0.18 keeps the backup/precautionary hold while unreadable"
    assert f.read_bytes() == before
    assert not list(app_dir().glob(name + ".bad*"))
