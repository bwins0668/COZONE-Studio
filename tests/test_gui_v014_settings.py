"""v0.14 G3, reconciled to v0.26.2 (search-only BT): 设置 → 「YouTube」, YouTube in the 并发 / 网络 / 画质 tables.

* TABS only grows at the end (the old pages keep their index); the retired 「BT 下载」 page is gone - a caller
  still asking for it lands on 常规 - and the remaining pages show the defaults;
* every YouTube / web value is saved and read back; the legacy bt_* preferences and ``limits['bt']`` stay stored
  data that a save never edits (no BT editor remains); bad values in settings.json come back as their defaults
  with a load_errors note, and the pages show the defaults then;
* the platform tables hold the web platforms only (BT has no row) and fit the default size, scrolling only when
  they outgrow it;
* the solver line comes from ``js_runtime.runtime_status()`` (ok / missing).

Offscreen, in-process Qt; a fresh %APPDATA% per test; the registry is never written.
"""
from __future__ import annotations

import json

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QCheckBox

from cozone.core.settings import PLATFORMS, Settings
from cozone.gui import settings_dialog as sdmod
from cozone.gui.settings_dialog import TABS, SettingsDialog
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def no_registry(monkeypatch):
    from cozone.core import autostart

    monkeypatch.setattr(autostart, "set_enabled", lambda on: True)


def _settings(og_tmp) -> Settings:
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    return s


def test_tabs_only_grow_at_the_end(fresh_appdata, og_tmp):
    sd = SettingsDialog(_settings(og_tmp), None, tab="bt")
    yt = SettingsDialog(_settings(og_tmp), None, tab="youtube")
    try:
        assert list(TABS.items())[:5] == [("general", 0), ("concurrency", 1), ("cookie", 2), ("network", 3),
                                          ("quality", 4)]
        # (v0.26.2: the built-in BT download is retired - its page is gone, YouTube moved up, 平台 stays last)
        assert "bt" not in TABS and TABS["youtube"] == 5 and TABS["platforms"] == 6
        assert len(TABS) == sd.tabs.count() == 7
        assert [sd.tabs.tabText(i) for i in range(sd.tabs.count())] == \
            ["常规", "并发与速度", "登录 / Cookie", "网络", "画质与大小", "YouTube", "平台"]
        # a caller still asking for the retired page lands on 常规; no BT controls can be reopened
        assert sd.tabs.currentIndex() == TABS["general"] == 0
        assert yt.tabs.currentIndex() == TABS["youtube"] == 5
    finally:
        sd.deleteLater()
        yt.deleteLater()


def test_the_pages_show_the_defaults(fresh_appdata, og_tmp):
    s = _settings(og_tmp)
    sd = SettingsDialog(s, None)
    try:
        # (v0.26.2: the BT editor is removed - the legacy bt_* preferences remain stored data without a page)
        assert not any(name.startswith("bt_") for name in vars(sd))
        assert not hasattr(sd, "_bt_tab") and not hasattr(sd, "bt_dir_check")
        assert not any(word in cb.text() for cb in sd.findChildren(QCheckBox)
                       for word in ("DHT", "PEX", "UPnP", ".torrent"))
        assert sd.yt_codec.currentData() == "compat" and sd.yt_pace.currentData() == "safe"
        assert [sd.yt_pace.itemText(i) for i in range(sd.yt_pace.count())] == \
            ["稳妥（视频之间 10–20 秒，推荐）", "较快（3 秒，容易被限流）"]
        assert [sd.yt_codec.itemText(i) for i in range(sd.yt_codec.count())][0].startswith("兼容优先")
        texts = " ".join(lab.text() for lab in sd.findChildren(sdmod.QLabel))
        assert "只影响频道 / 播放列表 / 订阅更新" in texts
        for gone in ("磁力链接要靠 DHT", "BT 永远直连", "上传限速太低会拖慢下载"):
            assert gone not in texts, gone
        from cozone.core.platforms import ADDED      # (v0.17: the rows of the new platforms follow YouTube's)

        for t in (sd.plat, sd.px, sd.quality_table):
            assert t.rowCount() == len(PLATFORMS) == 9 + len(ADDED) and t.item(8, 0).text() == "YouTube"
            # the retired BT platform has no row in any settings table
            assert all("BT" not in t.item(r, 0).text() for r in range(t.rowCount()))
    finally:
        sd.deleteLater()


def test_every_value_is_saved_and_read_back(fresh_appdata, og_tmp):
    s = _settings(og_tmp)
    # (v0.26.2: no BT editor remains - the legacy preferences are stored data a web/YouTube save must not edit)
    legacy_dir = str(og_tmp / "torrents")
    s.bt_dir = legacy_dir
    s.bt_down_kb, s.bt_up_kb, s.bt_port, s.bt_upnp = 50_000, 0, 51413, True
    s.bt_connections, s.bt_encryption = 800, "forced"
    s.bt_dht = s.bt_pex = s.bt_lsd = False
    s.bt_meta_minutes, s.bt_stall_minutes, s.bt_pick_files, s.bt_keep_awake = 5, 0, False, False
    s.limits["bt"] = 4
    sd = SettingsDialog(s, None)
    sd.yt_codec.setCurrentIndex(sd.yt_codec.findData("best"))
    sd.yt_pace.setCurrentIndex(sd.yt_pace.findData("fast"))
    sd._lim["youtube"].setValue(2)
    sd._save()
    assert sd.result() == 1
    t = Settings.load()
    assert not t.load_errors
    assert (t.yt_codec, t.yt_pace, t.limits["youtube"]) == ("best", "fast", 2)
    # the legacy BT values survive the save and the disk round trip untouched (no editor can change them)
    assert (t.bt_dir, t.limits["bt"], t.bt_down_kb, t.bt_up_kb, t.bt_port, t.bt_upnp) == \
        (legacy_dir, 4, 50_000, 0, 51413, True)
    assert (t.bt_connections, t.bt_encryption, t.bt_dht, t.bt_pex, t.bt_lsd) == (800, "forced", False, False, False)
    assert (t.bt_meta_minutes, t.bt_stall_minutes, t.bt_pick_files, t.bt_keep_awake) == (5, 0, False, False)
    assert t.bt_root() == legacy_dir and t.bt_limits()["encryption"] == "forced"
    sd.deleteLater()
    again = SettingsDialog(t, None)
    try:
        assert again.yt_codec.currentData() == "best" and again.yt_pace.currentData() == "fast"
        assert again._lim["youtube"].value() == 2
        assert not hasattr(again, "bt_dir")
    finally:
        again.deleteLater()


def test_bad_values_load_as_defaults_and_the_pages_show_them(fresh_appdata, og_tmp):
    raw = {"out_dir": str(og_tmp / "dl"), "bt_up_kb": -5, "bt_port": 70000, "bt_encryption": "rot13",
           "bt_connections": 3, "bt_stall_minutes": "forever", "yt_pace": "turbo", "yt_codec": "av2",
           "bt_dir": str(og_tmp / "dl" / "x" / "torrents")}
    (fresh_appdata / "settings.json").write_text(json.dumps(raw), "utf-8")
    s = Settings.load()
    notes = " ".join(s.load_errors)
    for key in ("bt_up_kb", "bt_port", "bt_encryption", "bt_connections", "bt_stall_minutes", "yt_pace", "yt_codec",
                "bt_dir"):
        assert key in notes, key
    # the legacy BT data is still sanitised to its defaults (it stays stored, but no page edits it any more)
    assert (s.bt_up_kb, s.bt_port, s.bt_encryption, s.bt_connections, s.bt_stall_minutes) == \
        (1024, 0, "enabled", 500, 60)
    assert s.bt_dir == "" and (s.yt_pace, s.yt_codec) == ("safe", "compat")
    sd = SettingsDialog(s, None)
    try:
        assert not any(name.startswith("bt_") for name in vars(sd))
        assert sd.yt_pace.currentData() == "safe" and sd.yt_codec.currentData() == "compat"
    finally:
        sd.deleteLater()


def test_the_platform_tables_fit_the_default_size(fresh_appdata, og_tmp):
    for tab in ("concurrency", "network", "quality"):
        sd = SettingsDialog(_settings(og_tmp), None, tab=tab)
        try:
            sd.setAttribute(Qt.WA_DontShowOnScreen, True)
            sd.show()
            QApplication.processEvents()
            t = {"concurrency": sd.plat, "network": sd.px, "quality": sd.quality_table}[tab]
            rows = sum(t.verticalHeader().sectionSize(i) for i in range(t.rowCount()))
            if t.rowCount() <= 11:
                assert rows <= t.viewport().height() and not t.verticalScrollBar().isVisible(), (tab, rows)
            else:
                assert t.verticalScrollBar().maximum() > 0, "v0.18 allows scrolling when all 15+ platform rows are shown"
                assert not t.horizontalHeader().isHidden(), "the platform headers remain visible while scrolling"
            # (v0.17: each cell's control has CELL_PAD px above and below it, CELL_SIDE at the sides; the rows are
            # exactly as tall as the tallest cell box - compact_rows - not the fixed control height of the BT era)
            boxes = [t.cellWidget(r, c) for r in range(t.rowCount()) for c in range(t.columnCount())]
            boxes = [w for w in boxes if w is not None]
            assert boxes, tab
            for w in boxes:
                m = w.layout().contentsMargins()
                assert (m.left(), m.top(), m.right(), m.bottom()) == (sdmod.CELL_SIDE, sdmod.CELL_PAD,
                                                                     sdmod.CELL_SIDE, sdmod.CELL_PAD), tab
            tallest = max(w.sizeHint().height() for w in boxes)
            assert t.verticalHeader().defaultSectionSize() == max(tallest + 1, t.fontMetrics().height() + 6), tab
        finally:
            sd.close()
            sd.deleteLater()


def test_the_solver_line(fresh_appdata, og_tmp, monkeypatch):
    from cozone.engines import js_runtime

    monkeypatch.setattr(js_runtime, "runtime_status", lambda: {"runtime": "deno", "version": "2.9.8", "path": "x",
                                                               "ejs": "0.8.0", "ok": True, "note": ""})
    sd = SettingsDialog(_settings(og_tmp), None, tab="youtube")
    assert sd.yt_solver.text() == "YouTube 解题器：deno 2.9.8 · ejs 0.8.0 正常"
    sd.deleteLater()
    missing = "没有找到 YouTube 解题器 deno，请重新安装 OmniGrab"
    monkeypatch.setattr(js_runtime, "runtime_status", lambda: {"runtime": "deno", "version": "", "path": "",
                                                               "ejs": "", "ok": False, "note": missing})
    sd = SettingsDialog(_settings(og_tmp), None, tab="youtube")
    try:
        assert sd.yt_solver.text() == "YouTube 解题器不可用：没有找到 YouTube 解题器 deno，请重新安装 OmniGrab"
    finally:
        sd.deleteLater()
    monkeypatch.setattr(js_runtime, "runtime_status", lambda: 1 / 0)
    assert sdmod.yt_solver_text() == ("YouTube 解题器不可用：ZeroDivisionError", False)


def test_the_real_solver_status_starts_no_process(fresh_appdata, og_tmp, monkeypatch):
    import subprocess

    def no(*a, **k):
        raise AssertionError("runtime_status must not start a process")

    monkeypatch.setattr(subprocess, "Popen", no)
    text, _ok = sdmod.yt_solver_text()
    assert text.startswith("YouTube 解题器")
