"""Search-only resource release: settings edit web/video preferences, preserving legacy BT data."""
from __future__ import annotations

import copy

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QCheckBox, QDialog

from cozone.core.settings import Settings
from cozone.gui import settings_dialog as SD
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def dialogs(monkeypatch, fresh_appdata, og_tmp):
    owned = []
    monkeypatch.setattr(SD, "yt_solver_text", lambda: ("Owned solver metadata", True))
    monkeypatch.setattr(SD.autostart, "set_enabled", lambda enabled: pytest.fail("settings must not touch registry"))
    def make(*, settings=None, tab="general"):
        settings = settings or Settings()
        settings.out_dir = str(og_tmp / "owned-video-downloads")
        settings.autostart = False
        settings.check_updates = False
        settings.auto_update_kernel = False
        settings.health_probe_scope = "off"
        dialog = SD.SettingsDialog(settings, tab=tab)
        owned.append(dialog)
        return dialog
    yield make
    for dialog in owned:
        dialog.reject()
        dialog.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_settings_have_no_bt_tab_network_or_transfer_controls(dialogs):
    dialog = dialogs(tab="youtube")
    labels = [dialog.tabs.tabText(index) for index in range(dialog.tabs.count())]
    assert labels == ["常规", "并发与速度", "登录 / Cookie", "网络", "画质与大小", "YouTube", "平台"]
    assert "bt" not in SD.TABS and dialog.tabs.currentIndex() == SD.TABS["youtube"]
    assert not any(name.startswith("bt_") for name in vars(dialog))
    assert not hasattr(dialog, "_bt_tab") and not hasattr(dialog, "bt_dir_check")
    assert not any(word in checkbox.text() for checkbox in dialog.findChildren(QCheckBox)
                   for word in ("DHT", "PEX", "UPnP", ".torrent"))
    assert dialog.global_download.maximum() == 2_000_000


def test_web_and_youtube_save_do_not_edit_legacy_bt_preferences(dialogs, monkeypatch):
    settings = Settings()
    settings.bt_dir = "legacy-invalid-relative-path"
    settings.bt_down_kb = 321
    settings.bt_up_kb = 123
    settings.bt_dht = False
    settings.bt_pex = False
    settings.bt_lsd = False
    settings.bt_port = 45454
    settings.bt_pick_files = False
    settings.limits["bt"] = 7
    legacy = {key: copy.deepcopy(value) for key, value in vars(settings).items() if key.startswith("bt_")}
    old_limit = settings.limits["bt"]
    dialog = dialogs(settings=settings)
    saved = []
    monkeypatch.setattr(settings, "confirm_reset", lambda: saved.append(True))
    dialog.speed_limit.setValue(543)
    dialog.global_download.setValue(987)
    dialog.max_tasks.setValue(3)
    dialog.file_workers.setValue(2)
    dialog.yt_codec.setCurrentIndex(dialog.yt_codec.findData("best"))
    dialog.yt_pace.setCurrentIndex(dialog.yt_pace.findData("fast"))
    dialog._save()
    assert saved == [True] and dialog.result() == QDialog.Accepted
    assert settings.speed_limit_kb == 543 and settings.global_download_kb == 987
    assert settings.max_tasks == 3 and settings.file_workers == 2
    assert settings.yt_codec == "best" and settings.yt_pace == "fast"
    assert {key: value for key, value in vars(settings).items() if key.startswith("bt_")} == legacy
    assert settings.limits["bt"] == old_limit


def test_legacy_bt_settings_navigation_cannot_reopen_removed_controls(dialogs):
    dialog = dialogs(tab="bt")
    assert dialog.tabs.currentIndex() == SD.TABS["general"]
    dialog.tabs.setCurrentIndex(SD.TABS["youtube"])
    dialog._matrix_modify("bt")
    assert dialog.tabs.currentIndex() == SD.TABS["youtube"]
    assert not hasattr(dialog, "bt_dir")
