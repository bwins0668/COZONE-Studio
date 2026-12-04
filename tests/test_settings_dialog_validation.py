"""SettingsDialog validation added in v0.7.1 (audit2 C3 / C4):

* 全局代理 is checked with the same rule as the per-platform 自定义 column (``normalize_proxy_url``): a
  scheme-less ``127.0.0.1:7890``, embedded spaces, ``host:abc`` and a full-width scheme refuse to save and the
  网络 tab is shown; a valid address is saved stripped; empty stays allowed.
* 「最多保留 N 条已结束任务」 is capped at ``MAX_SAVED_TASKS`` (the hard cap of tasks.json) instead of 100 000.
* Lowering it below the live count of ended tasks (``finished_tasks``, passed by the main window) asks for
  confirmation; No keeps the dialog open on the 常规 tab.
* v0.26.2 removed the BT editor. These cases no longer drive a page: the dialog has no ``bt_dir`` widget and
  ``TABS`` has no ``bt`` key; a normal save must not rewrite a legacy stored ``bt_dir``. Path rules stay on
  ``settings.bt_dir_problem``; cloud-folder names stay on ``synced_folder``.

Offscreen, in-process Qt (tests/qt_helpers.py); isolated %APPDATA% per test; message boxes are recorded,
never shown.
"""
from __future__ import annotations

import pytest

from cozone.core.settings import Settings
from cozone.gui import settings_dialog as sdmod
from cozone.gui.settings_dialog import TABS, SettingsDialog
from cozone.gui.task_archive import MAX_SAVED_TASKS
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def no_registry(monkeypatch):
    from cozone.core import autostart

    monkeypatch.setattr(autostart, "set_enabled", lambda on: True)


@pytest.fixture
def boxes(monkeypatch):
    """Record QMessageBox calls instead of showing them; ``answer`` is what question() returns."""
    rec = {"warning": [], "question": [], "answer": sdmod.QMessageBox.Yes}
    monkeypatch.setattr(sdmod.QMessageBox, "warning", lambda *a, **k: rec["warning"].append(a[2]) or None)
    monkeypatch.setattr(sdmod.QMessageBox, "question", lambda *a, **k: rec["question"].append(a[2]) or rec["answer"])
    return rec


def _settings(og_tmp) -> Settings:
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    return s


# ====================================================================== C3: global proxy
@pytest.mark.parametrize("bad", ["127.0.0.1:7890", "http://127.0.0.1:7890 extra", "socks5://host:abc",
                                 "\uff48ttp://127.0.0.1:7890", "ftp://x:1", "http://"])
def test_invalid_global_proxy_refuses_to_save_and_shows_network_tab(app, fresh_appdata, og_tmp, boxes, bad):
    s = _settings(og_tmp)
    s.proxy = "http://10.0.0.1:3128"
    s.save()
    sd = SettingsDialog(s, None, tab="general")
    sd.proxy.setText(bad)
    assert sd.global_proxy_invalid()
    sd._save()
    assert boxes["warning"] == [sdmod.PROXY_INVALID_TEXT]
    assert sd.tabs.currentIndex() == TABS["network"] and sd.result() == 0, "stays open on the 网络 tab"
    assert s.proxy == "http://10.0.0.1:3128" and Settings.load().proxy == "http://10.0.0.1:3128", "nothing saved"


@pytest.mark.parametrize("good, saved", [(" http://127.0.0.1:7890 ", "http://127.0.0.1:7890"),
                                         ("socks5h://user:pw@proxy.local:1080", "socks5h://user:pw@proxy.local:1080"),
                                         ("", ""), ("   ", "")])
def test_valid_or_empty_global_proxy_saves_normalized(app, fresh_appdata, og_tmp, boxes, good, saved):
    s = _settings(og_tmp)
    s.proxy = "http://old:1"
    sd = SettingsDialog(s, None, tab="network")
    sd.proxy.setText(good)
    assert not sd.global_proxy_invalid()
    sd._save()
    assert boxes["warning"] == [] and sd.result() == 1
    assert s.proxy == saved and Settings.load().proxy == saved
    assert s.effective_proxy() == (saved or None) if not s.use_system_proxy else True


def test_per_platform_check_still_comes_first(app, fresh_appdata, og_tmp, boxes):
    s = _settings(og_tmp)
    sd = SettingsDialog(s, None)
    pol, url = sd._pxw["x"]
    pol.setCurrentIndex(pol.findData("custom"))
    url.setText("127.0.0.1:1080")
    sd.proxy.setText("127.0.0.1:7890")
    sd._save()
    assert len(boxes["warning"]) == 1 and "X" in boxes["warning"][0] and sd.result() == 0
    assert sd.tabs.currentIndex() == TABS["network"]


# ====================================================================== C4: archive_keep cap + shrink warning
def test_archive_keep_range_is_the_hard_cap(app, fresh_appdata, og_tmp):
    s = _settings(og_tmp)
    s.archive_keep = 100_000                                   # a v0.7.0 settings.json may hold this
    sd = SettingsDialog(s, None)
    assert sd.archive_keep.maximum() == MAX_SAVED_TASKS == 2000 and sd.archive_keep.minimum() == 100
    assert sd.archive_keep.value() == MAX_SAVED_TASKS, "an over-cap stored value is shown clamped"
    assert str(MAX_SAVED_TASKS) in sd.archive_keep.toolTip()


def test_lowering_archive_keep_below_live_count_asks_first(app, fresh_appdata, og_tmp, boxes):
    s = _settings(og_tmp)
    s.archive_keep = 2000
    # no count known (constructed without finished_tasks): never asks
    sd0 = SettingsDialog(s, None)
    sd0.archive_keep.setValue(100)
    assert sd0.archive_keep_shrinks_below_count() == 0
    sd0._save()
    assert boxes["question"] == [] and s.archive_keep == 100
    s.archive_keep = 2000
    # 150 ended tasks live, keep lowered to 100 -> asks; No keeps the dialog open on 常规
    sd = SettingsDialog(s, None, tab="network", finished_tasks=150)
    sd.archive_keep.setValue(100)
    assert sd.archive_keep_shrinks_below_count() == 50
    boxes["answer"] = sdmod.QMessageBox.No
    sd._save()
    assert len(boxes["question"]) == 1 and "150" in boxes["question"][0] and "50" in boxes["question"][0]
    assert sd.result() == 0 and sd.tabs.currentIndex() == TABS["general"] and s.archive_keep == 2000
    boxes["answer"] = sdmod.QMessageBox.Yes
    sd._save()
    assert len(boxes["question"]) == 2 and sd.result() == 1 and s.archive_keep == 100
    # raising it, or lowering it while the list is below the new value, asks nothing
    s.archive_keep = 500
    sd2 = SettingsDialog(s, None, finished_tasks=150)
    sd2.archive_keep.setValue(200)
    assert sd2.archive_keep_shrinks_below_count() == 0
    sd2._save()
    sd3 = SettingsDialog(s, None, finished_tasks=150)
    sd3.archive_keep.setValue(1000)
    sd3._save()
    assert len(boxes["question"]) == 2 and s.archive_keep == 1000


# ====================================================================== v0.26.2: BT editor removed; stored rules remain
@pytest.mark.parametrize("bad, why", [(r"{dl}\bilibili\bt", "不能放在下载目录的平台文件夹（bilibili）里"),
                                      (r"{dl}\YouTube\torrents", "不能放在下载目录的平台文件夹（youtube）里"),
                                      ("{dl}", "不能是下载目录本身"), (r"relative\bt", "不是完整的文件夹路径"),
                                      (r"C:\a|b", "不是完整的文件夹路径")])
def test_an_unusable_bt_dir_is_still_rejected_by_the_stored_rule(app, fresh_appdata, og_tmp, bad, why):
    """The page is gone. The stored-path rule still rejects the same paths; the dialog cannot edit them."""
    from cozone.core.settings import bt_dir_problem

    s = _settings(og_tmp)
    assert bt_dir_problem(bad.format(dl=s.out_dir), s.out_dir) == why
    sd = SettingsDialog(s, None)
    assert "bt" not in TABS and not hasattr(sd, "bt_dir") and not hasattr(sd, "bt_dir_note")
    sd.deleteLater()


def test_the_bt_editor_is_gone_and_a_save_leaves_legacy_bt_dir(app, fresh_appdata, og_tmp, boxes):
    s = _settings(og_tmp)
    legacy = str(og_tmp / "torrents")
    s.bt_dir = legacy
    sd = SettingsDialog(s, None)
    assert "bt" not in TABS and not hasattr(sd, "bt_dir")
    sd._save()
    assert sd.result() == 1 and not boxes["warning"] and not boxes["question"]
    assert Settings.load().bt_dir == legacy, "no editor remains, so a normal save must not rewrite it"
    sd.deleteLater()


def test_synced_folder_still_names_cloud_roots(og_tmp):
    """Cloud-folder naming stayed as a path helper. It does not open a BT page or start a download."""
    assert sdmod.synced_folder(r"D:\Dropbox\bt") == "Dropbox"
    assert sdmod.synced_folder(r"E:\OneDrive - 某公司\下载\bt") == "OneDrive"
    assert sdmod.synced_folder(r"D:\downloads\bt") == ""
    assert sdmod.synced_folder(str(og_tmp / "OneDriveBackup" / "bt")) == "", "a name that only starts like it"
    assert sdmod.synced_folder(r"D:\Dropbox (个人)\bt") == "Dropbox"
    assert sdmod.synced_folder(r"D:\我的坚果云\bt") == "坚果云" and sdmod.synced_folder(r"D:\Nutstore\bt") == "坚果云"
    assert sdmod.synced_folder("") == ""

