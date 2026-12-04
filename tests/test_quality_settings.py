"""Video quality cap / file-size cap settings and the per-subscription download choice (v0.8), offline.

* ``Settings.quality_cap`` (per platform, one of ``QUALITY_HEIGHTS``, 0 = 原画) and ``Settings.max_file_mb``
  (0 = unlimited): defaults, save / load round trip, junk coerced to the default with a ``load_errors`` note,
  missing platforms filled
* 设置 → 画质与大小: a 7-row platform → combo table and the 「单个文件超过 N MB 时跳过」 spin box round-trip
* task creation (``_task_options``) fills ``TaskOptions.max_height / max_file_mb``; ``_refresh_spec`` re-applies
  the *current* caps to queued / retried / restored tasks, keeping a subscription's own 画质上限
* ``Subscription.images / videos / max_height`` (None = follow global): old files load, junk -> None,
  ``update_subscriptions`` applies the override, the 订阅 dialog shows it (「仅图片 · 720p」) and edits it
  through 「此订阅的下载内容…」
* ``--cli --max-height N --max-file-mb N``
"""
from __future__ import annotations

import json

import pytest
from PySide6.QtWidgets import QApplication, QDialog

from cozone import __main__ as og_main
from cozone.core import worker as W
from cozone.core.models import TaskOptions
from cozone.core.settings import PLATFORMS, QUALITY_HEIGHTS, Settings, app_dir, quality_label, valid_height
from cozone.core.subscriptions import Subscription, SubscriptionStore
from cozone.gui import main_window as mw
from cozone.gui import settings_dialog as sdmod
from cozone.gui import subscriptions_dialog as sd
from cozone.gui.main_window import MainWindow
from cozone.gui.settings_dialog import TABS, SettingsDialog
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw, sdmod)

IG = "https://www.instagram.com/nasa/"
TT = "https://www.tiktok.com/@scout2015"
BILI = "https://space.bilibili.com/2"


def _write_settings(data: dict) -> None:
    (app_dir() / "settings.json").write_text(json.dumps(data, ensure_ascii=False), "utf-8")


# ====================================================================== settings
def test_defaults_and_roundtrip(fresh_appdata):
    s = Settings()
    assert s.quality_cap == {p: 0 for p in PLATFORMS} and s.max_file_mb == 0
    assert all(s.max_height_for(p) == 0 for p in PLATFORMS) and s.file_size_cap() == 0
    s.quality_cap["bilibili"] = 1080
    s.quality_cap["douyin"] = 720
    s.max_file_mb = 500
    s.save()
    s2 = Settings.load()
    assert s2.load_errors == []
    assert s2.quality_cap["bilibili"] == 1080 and s2.quality_cap["douyin"] == 720 and s2.quality_cap["x"] == 0
    assert s2.max_height_for("bilibili") == 1080 and s2.file_size_cap() == 500
    assert QUALITY_HEIGHTS == (0, 2160, 1440, 1080, 720, 480, 360)
    assert [quality_label(h) for h in QUALITY_HEIGHTS] == ["原画", "2160p", "1440p", "1080p", "720p", "480p", "360p"]
    assert quality_label(None) == "" and quality_label("junk") == ""


def test_old_settings_file_gets_the_new_fields(fresh_appdata):
    _write_settings({"max_tasks": 3, "limits": {"x": 1}})
    s = Settings.load()
    assert s.load_errors == [] and s.quality_cap == {p: 0 for p in PLATFORMS} and s.max_file_mb == 0


def test_load_coerces_junk_with_notes(fresh_appdata):
    _write_settings({"quality_cap": {"instagram": "1080", "x": 900, "threads": "abc", "weibo": True,
                                     "bilibili": 1080.0, "douyin": -720, "extra": 5},
                     "max_file_mb": -5})
    s = Settings.load()
    caps = s.quality_cap
    assert caps["instagram"] == 1080, "a digit string is accepted"
    assert caps["bilibili"] == 1080, "an integral float is accepted"
    assert caps["x"] == caps["threads"] == caps["weibo"] == caps["douyin"] == 0
    assert caps["tiktok"] == 0, "a missing platform is filled"
    joined = "；".join(s.load_errors)
    for p in ("x", "threads", "weibo", "douyin"):
        assert f"quality_cap.{p}" in joined
    assert "quality_cap.instagram" not in joined and "quality_cap.tiktok" not in joined
    assert s.max_file_mb == 0 and "max_file_mb" in joined
    # wrong container types
    _write_settings({"quality_cap": [1080], "max_file_mb": "lots"})
    s = Settings.load()
    assert s.quality_cap == {p: 0 for p in PLATFORMS} and s.max_file_mb == 0
    assert any(e.startswith("quality_cap") for e in s.load_errors) and any(e.startswith("max_file_mb") for e in s.load_errors)
    _write_settings({"max_file_mb": "250"})
    assert Settings.load().max_file_mb == 250


def test_helpers_never_raise_on_hand_edited_values():
    s = Settings()
    s.quality_cap = "junk"
    assert s.max_height_for("x") == 0
    s.quality_cap = {"x": 123}
    assert s.max_height_for("x") == 0 and s.max_height_for("nope") == 0
    s.max_file_mb = -1
    assert s.file_size_cap() == 0
    s.max_file_mb = "x"
    assert s.file_size_cap() == 0
    assert valid_height(True) is None and valid_height("720") == 720 and valid_height(720.5) is None


# ====================================================================== subscriptions (store)
def test_subscription_override_fields(og_tmp):
    old = {"url": IG, "platform": "instagram", "ident": "nasa", "name": "NASA", "kind": "profile"}
    s = Subscription.from_dict(old)
    assert (s.images, s.videos, s.max_height) == (None, None, None) and not s.has_override
    assert s.override_text() == "" and s.media_choice(True, False) == (True, False)
    junk = Subscription.from_dict(dict(old, images="yes", videos=2, max_height=999))
    assert (junk.images, junk.videos, junk.max_height) == (None, None, None)
    both_off = Subscription.from_dict(dict(old, images=False, videos=False))
    assert (both_off.images, both_off.videos) == (None, None), "download nothing -> follow global"
    s2 = Subscription.from_dict(dict(old, images=1, videos=0, max_height="720"))
    assert (s2.images, s2.videos, s2.max_height) == (True, False, 720)
    assert s2.override_text() == "仅图片 · 720p"
    assert s2.media_choice(False, True) == (True, False)
    cases = [((False, True, None), "仅视频"), ((True, True, 0), "图片和视频 · 原画"), ((None, None, 1080), "1080p"),
             ((False, None, None), "不下图片"), ((None, False, 480), "不下视频 · 480p"), ((None, None, None), "")]
    for (i, v, h), text in cases:
        s.set_override(i, v, h)
        assert s.override_text() == text, (i, v, h)
    s.set_override(False, None, None)
    assert s.media_choice(True, True) == (False, True) and s.media_choice(False, True) == (False, True)
    # images=False overrides, videos follows the main window: global "images only" would give nothing -> global
    assert s.media_choice(True, False) == (True, False)
    # persisted through the store
    store = SubscriptionStore(og_tmp / "subs.json")
    sub, _ = store.add(IG)
    store.add(TT)
    assert store.set_override([sub.key], True, False, 720) == 1
    loaded = SubscriptionStore.load(store.path)
    a, b = loaded.find(IG), loaded.find(TT)
    assert (a.images, a.videos, a.max_height) == (True, False, 720)
    assert (b.images, b.videos, b.max_height) == (None, None, None)
    data = json.loads(store.path.read_text("utf-8"))
    assert {"images", "videos", "max_height"} <= set(data[0])


# ====================================================================== GUI
@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    w = MainWindow(s)
    w._set_paused(True)
    yield w
    w._health_timer.stop()
    w.sched.shutdown()
    if w._indexer is not None:
        w._indexer.stop()


def test_settings_dialog_quality_tab_roundtrip(win):
    w, s = win, win.s
    s.quality_cap["bilibili"] = 1080
    s.max_file_mb = 300
    sd_ = SettingsDialog(s, w, tab="quality")
    assert TABS["quality"] == 4 and sd_.tabs.currentIndex() == 4 and sd_.tabs.tabText(4) == "画质与大小"
    assert [sd_.tabs.tabText(i) for i in range(4)] == ["常规", "并发与速度", "登录 / Cookie", "网络"], "old tabs keep their index"
    # (v0.17: the default height fits the tables with all 11 platforms, at most 90 % of the screen)
    assert sd_.width() == 720 and sd_.height() == sd_.default_height() >= 560, "default size"
    t = sd_.quality_table
    assert t.rowCount() == len(PLATFORMS) and t.columnCount() == 2
    combos = sd_._qcap
    assert list(combos) == PLATFORMS
    assert [combos["x"].itemText(i) for i in range(combos["x"].count())] == \
        ["原画", "2160p", "1440p", "1080p", "720p", "480p", "360p"]
    assert combos["bilibili"].currentData() == 1080 and combos["x"].currentData() == 0
    assert sd_.max_file_mb.value() == 300 and sd_.max_file_mb.specialValueText() == "不限"
    texts = " ".join(lab.text() for lab in sd_.findChildren(sdmod.QLabel))
    assert "不会按新的画质或大小重新下载" in texts
    combos["douyin"].setCurrentIndex(combos["douyin"].findData(720))
    combos["bilibili"].setCurrentIndex(0)
    sd_.max_file_mb.setValue(0)
    sd_._save()
    assert sd_.result() == QDialog.Accepted
    s2 = Settings.load()
    assert s2.quality_cap["douyin"] == 720 and s2.quality_cap["bilibili"] == 0 and s2.max_file_mb == 0


def test_task_options_and_refresh_spec_follow_settings(win):
    w = win
    w.s.quality_cap["instagram"] = 720
    w.s.quality_cap["x"] = 1080
    w.s.max_file_mb = 200
    o = w._task_options("instagram", 0)
    assert isinstance(o, TaskOptions) and (o.max_height, o.max_file_mb) == (720, 200)
    w.input.setPlainText("https://x.com/nasa/status/123\nhttps://www.instagram.com/p/ABC123/")
    w._add_tasks()
    QApplication.processEvents()
    by_p = {t.spec.platform: t for t in w.sched.tasks.values()}
    assert by_p["x"].spec.options.max_height == 1080 and by_p["instagram"].spec.options.max_height == 720
    assert by_p["x"].spec.options.max_file_mb == 200
    # the cap changes while the tasks are queued: the scheduler's refresh hook applies the new values
    assert w.sched.refresh_spec == w._refresh_spec
    w.s.quality_cap["x"] = 480
    w.s.max_file_mb = 0
    w._refresh_spec(by_p["x"].spec)
    assert (by_p["x"].spec.options.max_height, by_p["x"].spec.options.max_file_mb) == (480, 0)
    # a task restored from an old tasks.json (no such fields) gets them too
    from cozone.core.models import TaskSpec
    old = TaskSpec.from_dict({"url": "https://x.com/nasa", "platform": "x", "kind": "profile", "out_dir": "o",
                              "options": {"images": True}})
    assert old.options.max_height == 0
    w._refresh_spec(old)
    assert old.options.max_height == 480


def test_update_subscriptions_applies_override(win):
    w = win
    w.s.quality_cap["instagram"] = 1080
    w.s.quality_cap["tiktok"] = 1080
    w.cb_img.setChecked(True)
    w.cb_vid.setChecked(True)
    ig, _ = w.subs.add(IG)
    w.subs.add(TT)
    w.subs.set_override([ig.key], False, True, 360)              # 仅视频 · 360p
    added, skipped = w.update_subscriptions(list(w.subs.items))
    assert (added, skipped) == (2, 0)
    by_url = {t.spec.url: t for t in w.sched.tasks.values()}
    o_ig, o_tt = by_url[IG].spec.options, by_url[TT].spec.options
    assert (o_ig.images, o_ig.videos, o_ig.max_height) == (False, True, 360)
    assert (o_tt.images, o_tt.videos, o_tt.max_height) == (True, True, 1080), "no override: follows global"
    # refresh before start keeps the subscription's own cap but follows a changed global cap otherwise
    w.s.quality_cap["instagram"] = 720
    w.s.quality_cap["tiktok"] = 720
    w._refresh_spec(by_url[IG].spec)
    w._refresh_spec(by_url[TT].spec)
    assert o_ig.max_height == 360 and o_tt.max_height == 720
    # 原画 (0) is an override too: it beats a global cap
    w.subs.set_override([ig.key], None, None, 0)
    w._refresh_spec(by_url[IG].spec)
    assert o_ig.max_height == 0 and w.subs.find(IG).override_text() == "原画"


def test_subscriptions_dialog_column_and_override_editor(win, monkeypatch):
    w = win
    ig, _ = w.subs.add(IG, "NASA")
    w.subs.add(TT, "scout")
    w.subs.set_override([ig.key], True, False, 720)
    w._open_subscriptions()
    dlg = w._subs_dlg
    heads = [dlg.table.horizontalHeaderItem(c).text() for c in range(dlg.table.columnCount())]
    assert heads[sd.COL_MEDIA] == "下载内容" and heads[-1] == "链接" and sd.COL_URL == len(heads) - 1
    assert sum(sd.COLUMN_WIDTHS) + 200 <= sd.DEFAULT_SIZE[0], "all fixed columns + ~200 px of 链接 fit"
    rows = {dlg.table.item(r, sd.COL_NAME).text(): r for r in range(dlg.table.rowCount())}
    assert dlg.table.item(rows["NASA"], sd.COL_MEDIA).text() == "仅图片 · 720p"
    assert dlg.table.item(rows["scout"], sd.COL_MEDIA).text() == ""
    assert dlg.table.item(rows["scout"], sd.COL_MEDIA).toolTip().endswith(sd.MEDIA_FOLLOW_TIP)
    # the context menu offers the editor
    m = dlg.context_menu_for([w.subs.find(TT)])
    assert sd.OVERRIDE_ACTION in [a.text() for a in m.actions()]
    m.deleteLater()
    # the editor: prefilled from the first subscription, OK disabled when both media boxes are off
    ed = sd.SubscriptionOverrideDialog([w.subs.find(IG)], dlg)
    assert ed.box_media.isChecked() and ed.cb_images.isChecked() and not ed.cb_videos.isChecked()
    assert ed.quality.currentData() == 720 and ed.quality.itemText(0) == "跟随全局"
    ok = ed.btns.button(sd.QDialogButtonBox.Ok)
    ed.cb_images.setChecked(False)
    assert not ok.isEnabled()
    ed.box_media.setChecked(False)
    assert ok.isEnabled() and ed.values() == (None, None, 720)
    ed.quality.setCurrentIndex(0)
    assert ed.values() == (None, None, None)
    ed.deleteLater()
    fresh = sd.SubscriptionOverrideDialog([w.subs.find(TT)], dlg)
    assert not fresh.box_media.isChecked() and fresh.quality.currentIndex() == 0 and fresh.values() == (None, None, None)
    fresh.deleteLater()

    # edit_override through a stubbed exec(): 仅视频 · 1080p on scout, then back to follow-global
    def fake_exec(self, choice=(False, True, 1080)):
        self.box_media.setChecked(choice[0] is not None)
        if choice[0] is not None:
            self.cb_images.setChecked(choice[0])
            self.cb_videos.setChecked(choice[1])
        self.quality.setCurrentIndex(max(0, self.quality.findData(choice[2])) if choice[2] is not None else 0)
        return QDialog.Accepted

    monkeypatch.setattr(sd.SubscriptionOverrideDialog, "exec", fake_exec)
    assert dlg.edit_override([w.subs.find(TT)])
    assert w.subs.find(TT).override_text() == "仅视频 · 1080p"
    rows = {dlg.table.item(r, sd.COL_NAME).text(): r for r in range(dlg.table.rowCount())}
    assert dlg.table.item(rows["scout"], sd.COL_MEDIA).text() == "仅视频 · 1080p"
    assert "仅视频 · 1080p" in dlg.status.text()
    assert json.loads(w.subs.path.read_text("utf-8"))[1]["max_height"] == 1080, "saved"
    monkeypatch.setattr(sd.SubscriptionOverrideDialog, "exec",
                        lambda self: fake_exec(self, (None, None, None)))
    assert dlg.edit_override([w.subs.find(TT), w.subs.find(IG)])
    assert not w.subs.find(TT).has_override and not w.subs.find(IG).has_override
    monkeypatch.setattr(sd.SubscriptionOverrideDialog, "exec", lambda self: QDialog.Rejected)
    assert not dlg.edit_override([w.subs.find(TT)]) and not dlg.edit_override([])
    # the button follows the selection
    dlg.table.clearSelection()
    assert not dlg.btn_override.isEnabled()
    dlg.table.selectRow(0)
    assert dlg.btn_override.isEnabled()
    dlg.close()


# ====================================================================== CLI
def test_cli_quality_flags(monkeypatch, og_tmp):
    seen = []

    class Em:
        ok, skip, fail = 1, 0, 0

    monkeypatch.setattr(W, "run_worker", lambda spec, em=None: seen.append(spec) or Em())
    assert og_main._cli([BILI, "--out", str(og_tmp), "--max-height", "720", "--max-file-mb", "50", "--raw"]) == 0
    assert (seen[-1].options.max_height, seen[-1].options.max_file_mb) == (720, 50)
    assert og_main._cli([BILI, "--out", str(og_tmp), "--raw"]) == 0
    assert (seen[-1].options.max_height, seen[-1].options.max_file_mb) == (0, 0)
    assert og_main._cli([BILI, "--out", str(og_tmp), "--max-height", "-1", "--raw"]) == 0
    assert seen[-1].options.max_height == 0, "negative -> best"
