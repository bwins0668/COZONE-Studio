"""v0.17 contract, the merge step: what joins the three contract parts together.

* settings that are only the defaults (``Settings.defaults_only()``: settings.json damaged without a usable backup,
  or held by another program without one) hold the queue before the task list comes back - whatever started the
  program - with one notice that stays (``mw_selfcheck.SETTINGS_LOCKED_KEY``);
* a missing tasks.json whose backup holds no task is no damage: nothing is told;
* the five windows that list platforms open with tasks of the two new platforms in the list, and show them under
  「我使用的平台」 where they have a row (no KeyError on a key the old tables lacked).
"""
from __future__ import annotations

import json
import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core import durable
from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.platforms import ADDED                    # (v0.18: every platform added since v0.17)
from cozone.core.scheduler import DONE, QUEUED, TaskState
from cozone.core.settings import PLATFORMS, Settings, app_dir, tasks_file
from cozone.gui import main_window as mw
from cozone.gui import mw_selfcheck as SC
from cozone.gui.main_window import MainWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)

IG = "https://www.instagram.com/nasa/"
TT = "https://www.tiktok.com/@scout2015"


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch):
    monkeypatch.setattr(durable, "_sleep", lambda s: None)       # (a held file is not waited for in real time)


@pytest.fixture
def windows(fresh_appdata, og_tmp):
    made: list[MainWindow] = []

    def make(s: Settings, **kw) -> MainWindow:
        w = MainWindow(s, **kw)
        made.append(w)
        return w

    yield make
    for w in made:
        w.hide()
        w.sched.shutdown()
        if w._indexer is not None:
            w._indexer.stop()
    QApplication.instance().setQuitOnLastWindowClosed(True)


def _settings(og_tmp, **kw) -> Settings:
    s = Settings.load()
    s.out_dir, s.restore_tasks, s.check_updates, s.load_errors = str(og_tmp / "dl"), True, False, []
    s.last_seen_version = "x"
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def _spin(cond, timeout=0.5) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _queued_list() -> None:
    f = tasks_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    states = [TaskState(TaskSpec(url=IG, platform="instagram", kind="profile", out_dir="E:\\dl"), status=QUEUED),
              TaskState(TaskSpec(url=TT, platform="tiktok", kind="profile", out_dir="E:\\dl"), status=QUEUED)]
    f.write_text(json.dumps([st.to_dict() for st in states], ensure_ascii=False), "utf-8")


# ====================================================================== settings that are only the defaults
@pytest.mark.parametrize("recovered, expected", [
    (None, False),
    ({"source": "bak", "at": 1.0, "aside": "settings.json.bad"}, False),
    ({"source": "locked", "at": 1.0, "aside": ""}, False),       # (held, but the backup was read)
    ({"source": "locked", "at": None, "aside": ""}, True),       # (held, and no backup: only the defaults)
    ({"source": "none", "at": None, "aside": "settings.json.bad"}, True),
])
def test_defaults_only_tells_when_nothing_of_the_file_was_used(recovered, expected):
    s = Settings()
    s.load_recovered = recovered
    assert s.defaults_only() is expected


def test_a_settings_file_held_without_a_backup_loads_as_defaults_only_and_never_saves(fresh_appdata):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("fault_inject", Path(__file__).parent / "tools" / "fault_inject.py")
    FI = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(FI)
    f = app_dir() / "settings.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"out_dir": "E:\\mine"}), "utf-8")
    with FI.hold_open(f, share_read=False, share_write=False):
        s = Settings.load()
        assert s.read_only is True and s.defaults_only() is True and s.out_dir != "E:\\mine"
        with pytest.raises(OSError):
            s.save()
    assert json.loads(f.read_text("utf-8")) == {"out_dir": "E:\\mine"}, "the held file is never written"
    assert not list(f.parent.glob("settings.json.bad*")), "held is not damaged: nothing is set aside"


@pytest.mark.parametrize("locked", [True, False], ids=["held", "damaged"])
@pytest.mark.parametrize("kw", [{}, {"start_in_tray": True}, {"resume_restored": True}],
                         ids=["visible", "tray", "takeover"])
def test_settings_that_are_only_the_defaults_hold_the_queue(windows, og_tmp, monkeypatch, locked, kw):
    spawned: list = []
    monkeypatch.setattr(S, "spawn_worker", lambda *a, **k: spawned.append(a) or (_ for _ in ()).throw(
        RuntimeError("no worker may start")))
    monkeypatch.setattr(MainWindow, "_tray_available", staticmethod(lambda: True))
    monkeypatch.setattr(MainWindow, "_tray_message", lambda self, title, text, force=False: None)
    _queued_list()
    s = _settings(og_tmp, max_tasks=3)
    s.load_recovered = ({"source": "locked", "at": None, "aside": ""} if locked
                        else {"source": "none", "at": None, "aside": "settings.json.bad"})
    s.read_only = locked
    w = windows(s, **kw)
    text = (SC.SETTINGS_UNREAD if locked else SC.SETTINGS_RESET).format(out=s.out_dir)
    assert len(w.sched.tasks) == 2 and w.sched.paused, "only the defaults: nothing goes on by itself"
    assert w.pause_act.text() == "继续队列"
    assert w.notices.sticky == text and SC.SETTINGS_LOCKED_KEY.startswith("local:")
    assert w.notices.count_of(SC.SETTINGS_LOCKED_KEY) == 1, "told once"
    assert not _spin(lambda: bool(spawned), 0.8), "nothing starts"
    assert all(t.status == QUEUED for t in w.sched.tasks.values())
    if kw.get("start_in_tray"):
        assert w._pending_restore and w._pending_restore[0] == text, "the hidden start's one balloon says it"


def test_settings_from_the_file_change_nothing_at_the_start(windows, og_tmp):
    _queued_list()
    w = windows(_settings(og_tmp))
    assert w.sched.paused, "a visible start with unfinished tasks waits as in v0.16"
    assert w.notices.count_of(SC.SETTINGS_LOCKED_KEY) == 0


# ====================================================================== tasks.json: no damage, nothing to tell
def test_a_missing_task_list_with_an_empty_backup_tells_nothing(windows, og_tmp):
    bak = durable.bak_path(tasks_file())
    bak.parent.mkdir(parents=True, exist_ok=True)
    bak.write_text("[]", "utf-8")
    w = windows(_settings(og_tmp))
    assert len(w.sched.tasks) == 0 and not w.sched.paused
    assert w.statusBar().currentMessage() == "" and w.notices.current in (None, "")
    assert not list(bak.parent.glob("tasks.json.bad*"))


# ====================================================================== the five windows that list platforms
def test_the_platform_windows_open_with_tasks_of_the_new_platforms(windows, og_tmp):
    from cozone.gui import login_dialog as ld
    from cozone.gui.cookie_dialog import CookieStatusDialog
    from cozone.gui.maintenance_dialog import MaintenanceDialog
    from cozone.gui.settings_dialog import SettingsDialog

    s = _settings(og_tmp, restore_tasks=False)
    w = windows(s)
    w._set_paused(True)
    urls = {"sites": "https://example.org/gallery/1", "bluesky": "https://bsky.app/profile/someone.bsky.social",
            "niconico": "https://www.nicovideo.jp/user/12345/video", "pinterest": "https://www.pinterest.com/someone/",
            "twitch": "https://www.twitch.tv/someone/videos", "tumblr": "https://www.tumblr.com/someone",
            "lanzou": "https://wwp.lanzoup.com/iABC123", "quark": "https://pan.quark.cn/s/abc123",
            "uc": "https://drive.uc.cn/s/abc123", "baidu": "https://pan.baidu.com/s/1abc123",
            "pan123": "https://www.123pan.com/s/abc123", "aliyun": "https://www.alipan.com/s/abc123",
            "ctfile": "https://url84.ctfile.com/f/123-456", "xunlei": "https://pan.xunlei.com/s/abc123",
            "cloud189": "https://cloud.189.cn/t/abc123", "cloud139": "https://yun.139.com/w/i/abc123",
            "pikpak": "https://mypikpak.com/s/abc123", "gofile": "https://gofile.io/d/abc123",
            "pixeldrain": "https://pixeldrain.com/u/abc123", "mediafire": "https://www.mediafire.com/file/abc123/a.zip/file",
            "gdrive": "https://drive.google.com/file/d/abc123/view",
            "kuaishou": "https://www.kuaishou.com/short-video/3x9a8b7c",
            "zhihu": "https://www.zhihu.com/question/10/answer/20", "wechat": "https://mp.weixin.qq.com/s/abc123",
            "telegram": "https://t.me/s/channel_demo/42", "github": "https://github.com/owner/repo/releases",
            "pixiv": "https://www.pixiv.net/artworks/12345678"}
    assert set(urls) == set(ADDED), "every added platform needs an explicit task witness"
    profile_kind = {"bluesky", "niconico", "pinterest", "twitch", "tumblr"}
    for key in ADDED:
        kind = "profile" if key in profile_kind else "collection" if key == "github" else "single"
        st = TaskState(spec=TaskSpec(url=urls[key], platform=key, kind=kind,
                                     out_dir=s.out_dir))
        st.status, st.ended = DONE, time.time()
        w.sched.restore(st)
    _spin(lambda: False, 0.1)
    shown = w._platform_scope()[0]
    assert set(ADDED) <= set(shown), "a platform in use is one of 「我使用的平台」"
    sd = SettingsDialog(w.s, w, tab="concurrency")
    try:
        mine = [p for r, p in enumerate(PLATFORMS) if not sd.plat.isRowHidden(r)]
        assert set(ADDED) <= set(mine), mine
        for key in ADDED:
            assert key in sd._slp, key
        sd.show_all_btn.click()
        assert all(not sd.plat.isRowHidden(r) for r in range(sd.plat.rowCount()))
        sd._save()
        again = Settings.load()
        for key in ADDED:
            assert key in again.limits and key in again.sleep, key
    finally:
        sd.deleteLater()
    made = []
    try:
        lm = ld.LoginManager(w, w.s)
        cd = CookieStatusDialog(w, w.s)
        mt = MaintenanceDialog(w.s, lib=w.library, sched=w.sched, parent=w)
        made = [lm, cd, mt]
        hd = w._open_health()
        cd.wait_idle(10)
        mt.wait_idle(20)
        for d in (lm, cd, hd):
            d.show_all_btn.click()
        _spin(lambda: False, 0.1)
    finally:
        for d in made:
            if hasattr(d, "shutdown"):
                d.shutdown()
            d.close()
            d.deleteLater()
        if w._health_dlg is not None:
            w._health_dlg.close()
        _spin(lambda: False, 0.1)
