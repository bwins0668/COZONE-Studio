"""v0.17 G1: the settings window holds the new platforms.

* with 「显示全部平台」 the three platform tables (并发与速度 / 网络 / 画质与大小) show all 11 rows at the new
  default size without a scroll bar, at 100 % (in process) and at 150 % (a child process on a 2560 x 1600
  offscreen screen); the 「BT 下载」 page does not scroll either; v0.18: with more than 11 rows a table may scroll -
  its header stays put and every row keeps its height (and its margins, below);
* the default height is at most 90 % of the screen's available height and never below 560 px (a small screen can
  still shrink it: the minimum size is unchanged);
* every control in a platform table's cell keeps >= 2 px to the row's edges (cell_box: 3 px above and below);
* 「我使用的平台」 has a check box for every web platform, the new ones included.

Offscreen; a fresh %APPDATA% per test; the registry is never written.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from cozone.core import platforms as PF
from cozone.core.settings import PLATFORMS, Settings
from cozone.gui import settings_dialog as SD
from cozone.gui.settings_dialog import SettingsDialog
from tests import qt_helpers

ROOT = Path(__file__).resolve().parents[1]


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


def _open(og_tmp, tab: str) -> SettingsDialog:
    sd = SettingsDialog(_settings(og_tmp), None, tab=tab)
    sd.setAttribute(Qt.WA_DontShowOnScreen, True)
    if not sd.show_all_btn.show_all:
        sd.show_all_btn.toggle()
    sd.show()
    QApplication.processEvents()
    return sd


def _fits(t) -> tuple[int, int, bool]:
    rows = sum(t.verticalHeader().sectionSize(i) for i in range(t.rowCount()) if not t.isRowHidden(i))
    return rows, t.viewport().height(), t.verticalScrollBar().maximum() == 0


FIT_ROWS = 11                   # v0.18: up to this many rows never scroll; more may


def _scrolls_with_a_fixed_header(t) -> None:
    """(v0.18) A table with more than FIT_ROWS rows may scroll: every row keeps the compact height, the header stays
    where it is while the table scrolls, and the last row can be scrolled into view."""
    vh, hh = t.verticalHeader(), t.horizontalHeader()
    shown = [i for i in range(t.rowCount()) if not t.isRowHidden(i)]
    assert {vh.sectionSize(i) for i in shown} == {vh.defaultSectionSize()}
    top, bar = hh.geometry().top(), t.verticalScrollBar()
    bar.setValue(bar.maximum())
    QApplication.processEvents()
    assert hh.isVisible() and hh.geometry().top() == top
    assert t.viewport().rect().contains(t.visualRect(t.model().index(shown[-1], 0)).center())
    bar.setValue(0)


def test_the_platform_tables_show_eleven_rows_without_a_scroll_bar(fresh_appdata, og_tmp, monkeypatch):
    monkeypatch.setattr(SD, "available_height", lambda w: 1400)
    assert len(PLATFORMS) == 9 + len(PF.ADDED)              # (v0.18: 15 with every platform on; 11 in v0.17)
    for tab, name in (("concurrency", "plat"), ("network", "px"), ("quality", "quality_table")):
        sd = _open(og_tmp, tab)
        try:
            t = getattr(sd, name)
            n = len(PLATFORMS)
            assert t.rowCount() == n and not any(t.isRowHidden(i) for i in range(n)), tab
            rows, view, no_scroll = _fits(t)
            if n <= FIT_ROWS:
                assert rows <= view and no_scroll, (tab, rows, view, sd.size())
            else:
                _scrolls_with_a_fixed_header(t)
            assert sd.width() == SD.DEFAULT_WIDTH and sd.height() >= SD.MIN_DEFAULT_HEIGHT
        finally:
            sd.close()
            sd.deleteLater()


def test_the_bt_settings_page_is_retired(fresh_appdata, og_tmp, monkeypatch):
    # v0.26.2: built-in BT retired — the dedicated BT settings page (bt_scroll /
    # bt_dir / bt_pex / bt_dht / bt_lsd) is gone. "bt" is no longer a tab; opening
    # it falls back to 常规. Authoritative: test_v0262_bt_retired.py (matrix excludes bt).
    monkeypatch.setattr(SD, "available_height", lambda w: 1400)
    assert "bt" not in SD.TABS
    sd = _open(og_tmp, "bt")
    try:
        assert sd.tabs.currentIndex() == SD.TABS["general"]
        for gone in ("bt_scroll", "bt_dir", "bt_pex", "bt_dht", "bt_lsd"):
            assert not hasattr(sd, gone), gone
    finally:
        sd.close()
        sd.deleteLater()


def test_the_default_height_follows_the_screen(fresh_appdata, og_tmp, monkeypatch):
    monkeypatch.setattr(SD, "available_height", lambda w: 1400)
    sd = SettingsDialog(_settings(og_tmp), None)
    tall = sd.height()
    assert SD.MIN_DEFAULT_HEIGHT <= tall <= int(1400 * SD.SCREEN_SHARE)
    sd.deleteLater()
    monkeypatch.setattr(SD, "available_height", lambda w: 640)          # a 1000 x 640 screen
    sd = SettingsDialog(_settings(og_tmp), None)
    assert SD.MIN_DEFAULT_HEIGHT <= sd.height() <= min(tall, int(640 * SD.SCREEN_SHARE))
    assert sd.minimumHeight() <= SD.MIN_DEFAULT_HEIGHT                 # (it can still be made smaller)
    sd.deleteLater()
    monkeypatch.setattr(SD, "available_height", lambda w: 0)            # no screen known: what the content needs
    sd = SettingsDialog(_settings(og_tmp), None)
    assert sd.height() == tall
    sd.deleteLater()


def test_cell_controls_keep_off_the_row_edges(fresh_appdata, og_tmp, monkeypatch):
    monkeypatch.setattr(SD, "available_height", lambda w: 1400)
    for tab, name in (("concurrency", "plat"), ("cookie", "ck"), ("network", "px"), ("quality", "quality_table")):
        sd = _open(og_tmp, tab)
        try:
            t = getattr(sd, name)
            checked = 0
            for r in range(t.rowCount()):
                if t.isRowHidden(r):
                    continue
                for c in range(t.columnCount()):
                    box = t.cellWidget(r, c)
                    if box is None:
                        continue
                    inner = box.layout().itemAt(0).widget()
                    g = inner.geometry()
                    assert g.top() >= 2 and box.height() - g.bottom() - 1 >= 2, (tab, r, c, g, box.height())
                    assert t.rowHeight(r) >= box.height(), (tab, r, c)
                    checked += 1
            assert checked >= t.rowCount(), tab
        finally:
            sd.close()
            sd.deleteLater()


def test_my_platforms_lists_the_new_platforms(fresh_appdata, og_tmp):
    sd = SettingsDialog(_settings(og_tmp), None)
    try:
        assert list(sd.my_boxes) == list(PF.keys(web=True))
        for key in PF.ADDED:                                         # (v0.18: every platform added since v0.17)
            assert key in sd.my_boxes and sd.my_boxes[key].text() == PF.label(key)
    finally:
        sd.deleteLater()


CHILD = r"""
import json, sys
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication
app = QApplication(sys.argv)
from cozone.gui import theme
from cozone.core.settings import Settings
s = Settings.load()
s.check_updates = False
theme.bootstrap(app, "dark")
from cozone.gui import settings_dialog as SD
out = {"screen": app.primaryScreen().availableGeometry().height()}
for tab, name in (("concurrency", "plat"), ("network", "px"), ("quality", "quality_table")):
    sd = SD.SettingsDialog(s, None, tab=tab)
    sd.setAttribute(Qt.WA_DontShowOnScreen, True)
    sd.show_all_btn.toggle()
    sd.show()
    app.processEvents()
    t = getattr(sd, name)
    vh = t.verticalHeader()
    rows = sum(vh.sectionSize(i) for i in range(t.rowCount()) if not t.isRowHidden(i))
    same = {vh.sectionSize(i) for i in range(t.rowCount()) if not t.isRowHidden(i)} == {vh.defaultSectionSize()}
    out[tab] = [sd.height(), rows, t.viewport().height(), t.verticalScrollBar().maximum(), t.rowCount(), same,
                t.horizontalHeader().isVisible()]
    sd.close()
print("@@" + json.dumps(out))
"""


def test_at_150_percent_nothing_scrolls(fresh_appdata, og_tmp, child_env):
    (og_tmp / "screen.json").write_text(json.dumps({"screens": [{
        "name": "OG", "x": 0, "y": 0, "width": 2560, "height": 1600, "logicalDpi": 96, "logicalBaseDpi": 96,
        "dpr": 1}]}), "utf-8")
    env = child_env(fresh_appdata.parent, QT_SCALE_FACTOR="1.5")
    env["QT_QPA_PLATFORM"] = "offscreen:configfile=screen.json"       # (a relative path: ':' splits the options)
    env["PYTHONPATH"] = str(ROOT)
    r = subprocess.run([sys.executable, "-X", "utf8", "-c", CHILD], env=env, cwd=str(og_tmp), capture_output=True,
                       text=True, encoding="utf-8", timeout=120)
    line = next((ln for ln in r.stdout.splitlines() if ln.startswith("@@")), None)
    assert line, (r.returncode, r.stdout[-2000:], r.stderr[-3000:])
    out = json.loads(line[2:])
    assert out["screen"] > 1000, out                                   # (2560 x 1600 at 150 %)
    for tab in ("concurrency", "network", "quality"):
        height, rows, view, scroll, count, same, header = out[tab]
        assert count == len(PLATFORMS) and same and header, (tab, out[tab])
        if count <= FIT_ROWS:
            assert rows <= view and scroll == 0, (tab, out[tab])
        assert height <= int(out["screen"] * 0.9), (tab, out[tab])
