"""L3 (v0.90) - the standalone player window.  Offline: the media player is a stand-in, nothing is fetched."""
from __future__ import annotations

from types import SimpleNamespace
import threading

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, SIGNAL, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QLabel, QMessageBox, QPushButton, QWidget

from cozone.core import db_credentials, settings
from cozone.core.cinema_models import CinemaItem
from cozone.core.javdb_models import JavdbStreamCandidate
from cozone.gui.studio import javdb_player_window as mod
from cozone.gui.studio.javdb_player_host import JavdbPlayerHost
from tests import qt_helpers


@pytest.fixture(scope="module")
def qapp(request):
    return qt_helpers.qapp(request)


class FakeMp(QObject):
    positionChanged = Signal(int)
    durationChanged = Signal(int)
    playbackStateChanged = Signal(object)
    mediaStatusChanged = Signal(object)
    hasVideoChanged = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pos, self.dur, self.paused = 0, 7_200_000, False

    def position(self):
        return self.pos

    def setPosition(self, ms):
        self.pos = int(ms)

    def duration(self):
        return self.dur

    def pause(self):
        self.paused = True

    def play(self):
        self.paused = False

    def stop(self):
        self.pos = 0

    def setSource(self, _url):
        pass

    def hasVideo(self):
        return True

    def videoSink(self):
        return None


def item(n: int, title: str = "秘密片名") -> CinemaItem:
    return CinemaItem(key=f"k{n}", title=f"ABC-{n:03d} {title}", source_id="javdb", source_name="JavDB",
                      vod_id=f"id{n}", remarks=f"ABC-{n:03d} · 120 分钟")


def cand(n: int, quality: str = "") -> JavdbStreamCandidate:
    return JavdbStreamCandidate(url=f"https://cdn.example.com/{n}/index.m3u8", label=f"线路 {n}", kind="full",
                                quality=quality)


@pytest.fixture
def make(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "app_dir", lambda: tmp_path)
    monkeypatch.setattr(db_credentials, "default_credentials_path", lambda: tmp_path / "db-module" / "c.bin")
    made = []

    def _make(parent=None):
        w = mod.JavdbPlayerWindow(lambda: None, parent)
        calls = []

        def play_episode(it, route, ep, *, resume_ms=0, headers=None, **_kw):
            if w.player._mp is None:
                w.player._mp = FakeMp(w)
            calls.append(SimpleNamespace(item=it, url=ep.url, resume_ms=resume_ms, headers=headers))
            w.player._cur_item, w.player._cur_route, w.player._cur_episode = it, route, ep
            w.player._playback_generation += 1
            w.player._dur_ms = w.player._mp.dur
            w.player.playback_generation_changed.emit(w.player._playback_generation)
            w.player._mp.pos = resume_ms
            return True

        w.player.play_episode = play_episode
        w.calls = calls
        made.append(w)
        return w

    yield _make
    for w in made:
        w.shutdown()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


@pytest.fixture
def win(make):
    w = make()
    assert w.play(item(1), [cand(1, "1080p"), cand(2, "720p")], headers_for=lambda u: {"Referer": u})
    QApplication.processEvents()
    return w


def click(w, name):
    btn = w.findChild(QPushButton, name)
    assert btn is not None and not btn.isHidden(), name
    QTest.mouseClick(btn, Qt.LeftButton)
    QApplication.processEvents()
    return btn


# ------------------------------------------------------------------------------------------------ basics
def test_plays_in_own_top_level_window(win):
    assert win.isWindow() and win.parent() is None and win.isVisible()
    assert win.host.window() is win and win.host.is_expanded
    assert win.host._compact_bar.isHidden() and win.host._collapse_btn.isHidden()
    assert not win.testAttribute(Qt.WA_QuitOnClose)
    assert win.calls[0].url == cand(1).url and win.calls[0].headers == {"Referer": cand(1).url}


def test_empty_candidates_refused(make):
    assert make().play(item(1), [], headers_for=lambda u: {}) is False


def test_standalone_host_never_collapses_and_default_host_still_does(win, qapp):
    win.host.collapse_stage()
    assert win.host.is_expanded
    plain = JavdbPlayerHost(lambda: None)
    assert not plain.is_expanded and not plain._compact_bar.isHidden()
    plain.shutdown()


def test_title_privacy(win):
    texts = [win.windowTitle(), win.calls[0].item.title]
    texts += [c.text() for c in win.findChildren(QLabel)] + [b.text() + b.toolTip() for b in win.findChildren(QPushButton)]
    assert win.windowTitle() == "ABC-001"
    assert not any("秘密片名" in t or "JavDB" in t for t in texts)
    assert win.calls[0].item.poster_url == ""


def test_number_never_falls_back_to_the_title():
    it = CinemaItem(key="k", title="JavDB Aq5QRO", source_id="j", source_name="J", vod_id="Aq5QRO")
    assert mod.movie_number(it) == "Aq5QRO"
    assert mod.movie_number(CinemaItem(key="k", title="FC2-5007383 片名", source_id="j", source_name="J")) == "FC2-5007383"


def test_min_size(win):
    assert (win.minimumWidth(), win.minimumHeight()) == (720, 480)
    win.resize(100, 100)
    QApplication.processEvents()
    assert win.width() == 720 and win.height() <= 520
    for b in win.tool_row.findChildren(QPushButton):
        if not b.isHidden():
            assert win.tool_row.rect().contains(b.geometry()), b.text()


def test_first_show_is_centred_on_the_parent_window(make, qapp):
    parent = QWidget()
    parent.setGeometry(40, 60, 720, 500)
    parent.show()
    w = make(parent)
    w.resize(720, 480)
    w._present()
    assert abs(w.geometry().center().x() - parent.geometry().center().x()) <= 60
    parent.close()


# ------------------------------------------------------------------------------------------------ lines
def test_line_switch_keeps_position(win):
    combo = win.findChild(QComboBox, "dbPlayerLine")
    assert not combo.isHidden() and combo.count() == 2
    win.player._mp.pos = 654_321
    combo.setCurrentIndex(1)
    combo.activated.emit(1)
    assert win.calls[-1].url == cand(2).url and win.calls[-1].resume_ms == 654_321


def test_quality_switch_keeps_position(win):
    combo = win.findChild(QComboBox, "dbPlayerQuality")
    assert [combo.itemText(i) for i in range(combo.count())] == ["1080p", "720p"]
    win.player._mp.pos = 90_000
    combo.activated.emit(1)
    assert win.calls[-1].url == cand(2).url and win.calls[-1].resume_ms == 90_000
    assert win.line_combo.currentIndex() == 1


def test_line_and_quality_hidden_when_there_is_no_choice(win):
    win.play(item(2), [cand(1)], headers_for=lambda u: {})
    assert win.line_combo.isHidden() and win.quality_combo.isHidden()
    win.play(item(2), [cand(1), cand(2)], headers_for=lambda u: {})
    assert not win.line_combo.isHidden() and win.quality_combo.isHidden()


# ------------------------------------------------------------------------------------------------ tool buttons
def test_ab_button(win):
    win.player._mp.pos = 10_000
    click(win, "dbPlayerAb")
    assert win.ab.state == "a" and "00:00:10" in win.ab_btn.text()
    win.player._mp.pos = 20_000
    click(win, "dbPlayerAb")
    win.player._mp.positionChanged.emit(20_100)
    assert win.player._mp.pos == 10_000
    click(win, "dbPlayerAb")
    assert win.ab.state == "none" and not win.ab_btn.isChecked()


def test_step_buttons(win):
    win.player._mp.pos = 10_000
    click(win, "dbPlayerStep")
    assert win.player._mp.pos == 10_040 and win.player._mp.paused
    click(win, "dbPlayerStepBack")
    assert win.player._mp.pos == 10_000


def test_rotate_and_mirror_buttons(win):
    click(win, "dbPlayerRotate")
    assert win.transform.rotation == 90 and "90" in win.rotate_btn.text()
    click(win, "dbPlayerMirror")
    assert win.transform.mirrored and win.mirror_btn.isChecked()


def test_sleep_button_and_menu(win, monkeypatch):
    shown = []
    monkeypatch.setattr(win.sleep_menu, "popup", lambda p: shown.append(p))
    click(win, "dbPlayerSleep")
    assert shown
    act = {a.text(): a for a in win.sleep_menu.actions()}
    act["15 分钟"].trigger()
    assert win.sleep.mode == "timer" and "15:00" in win.sleep_btn.text()
    act["播完本片"].trigger()
    assert win.sleep_btn.text() == "播完即停"
    act["关闭定时"].trigger()
    assert win.sleep_btn.text() == "定时关闭"


def test_sleep_end_closes_even_without_auto_next(win):
    closed = []
    win.closed.connect(lambda: closed.append(1))
    win.player.set_auto_next(False)
    win.enqueue(item(2))
    win.sleep.set("end")
    win.player._mp.mediaStatusChanged.emit(SimpleNamespace(name="EndOfMedia"))
    QTest.qWait(30)
    assert closed and not win.isVisible()


def test_ontop_button(win):
    click(win, "dbPlayerOnTop")
    assert win.on_top and win.isVisible()
    click(win, "dbPlayerOnTop")
    assert not win.on_top and win.isVisible()


def test_help_button_lists_only_real_shortcuts(win):
    click(win, "dbPlayerHelp")
    assert win.help_card.isVisible()
    assert win.rect().contains(win.help_card.geometry())
    QTest.keyClick(win, Qt.Key_Escape)
    assert not win.help_card.isVisible() and win.isVisible()


def test_help_close_button(win):
    win.help_card.toggle()
    click(win, "dbPlayerHelpClose")
    assert not win.help_card.isVisible()


def test_panel_button(win):
    win.resize(1200, 700)
    QApplication.processEvents()
    assert win.panel_shown
    click(win, "dbPlayerPanel")
    assert not win.panel_shown
    click(win, "dbPlayerPanel")
    assert win.panel_shown and win.panel_btn.isChecked()


def test_narrow_window_folds_the_panel(win):
    win.resize(1200, 700)
    QApplication.processEvents()
    win.resize(800, 600)
    QApplication.processEvents()
    assert not win.panel_shown and win.width() == 800
    win.resize(1200, 700)
    QApplication.processEvents()
    assert win.panel_shown


def test_remember_button(win, tmp_path):
    store = tmp_path / "db-module"
    assert not win.remember and not store.exists()
    click(win, "dbPlayerRemember")
    assert win.remember and store.exists()
    click(win, "dbPlayerRemember")
    assert not win.remember


def test_login_button_only_for_login_errors(win):
    asked = []
    win.login_requested.connect(lambda: asked.append(1))
    win.host.playback_error_classified.emit("network_error", "x")
    assert win.login_btn.isHidden()
    win.host.playback_error_classified.emit("session_expired", "x")
    click(win, "dbPlayerLogin")
    assert asked == [1]


def test_every_visible_tool_button_is_covered_and_connected(win):
    known = {"dbPlayerAb", "dbPlayerStep", "dbPlayerStepBack", "dbPlayerRotate", "dbPlayerMirror", "dbPlayerSleep",
             "dbPlayerRemember", "dbPlayerOnTop", "dbPlayerHelp", "dbPlayerPanel", "dbPlayerLogin"}
    buttons = win.tool_row.findChildren(QPushButton)
    assert {b.objectName() for b in buttons} == known
    for b in buttons + win.panel.findChildren(QPushButton):
        assert b.receivers(SIGNAL("clicked()")) + b.receivers(SIGNAL("clicked(bool)")) > 0, b.text()


def test_reachable_player_signals_have_receivers(win):
    for sig in ("pip_requested()", "next_episode_requested()", "prev_episode_requested()", "episode_finished()",
                "status_message(QString)", "back_to_discover_requested()", "fullscreen_toggled(bool)",
                "fullscreen_drawer_requested()", "playback_failed(QString)"):
        assert win.player.receivers(SIGNAL(sig)) > 0, sig
    assert win.player.widescreen_btn.isHidden() and win.player.record_btn.isHidden()


def test_hidden_actions_configured(make):
    w = make()
    if hasattr(w.player, "hidden_actions"):
        assert mod._HIDDEN_ACTIONS <= set(w.player.hidden_actions)


# ------------------------------------------------------------------------------------------------ queue
def test_queue_next_prev_and_resolve(win):
    asked = []
    win.resolve_requested.connect(asked.append)
    assert win.player.next_ep_btn.isHidden() and not win.has_queue_next()
    assert win.enqueue(item(2)) and not win.enqueue(item(2))
    assert win.has_queue_next() and not win.player.next_ep_btn.isHidden()
    win.player.next_episode_requested.emit()
    assert [i.vod_id for i in asked] == ["id2"]
    win.play(item(2), [cand(1)], headers_for=lambda u: {})
    assert not win.has_queue_next()
    win.player.prev_episode_requested.emit()
    assert asked[-1].vod_id == "id1"


def test_replace_keeps_the_pending_queue(win):
    win.enqueue(item(2))
    win.play(item(9), [cand(1)], headers_for=lambda u: {})
    assert [q.vod_id for q in win._queue] == ["id9", "id2"]


def test_finished_advances_once(win):
    asked = []
    win.resolve_requested.connect(asked.append)
    win.enqueue(item(2))
    win.player.episode_finished.emit()
    win.player.episode_finished.emit()
    assert len(asked) == 1


def test_queue_row_buttons(win):
    asked = []
    win.resolve_requested.connect(asked.append)
    win.enqueue(item(2))
    rows = [b for b in win.findChildren(QPushButton, "dbPlayerQueueItem") if b.isEnabled() and not b.isHidden()]
    rows[-1].click()
    assert asked[0].vod_id == "id2"
    [b for b in win.findChildren(QPushButton, "dbPlayerQueueRemove") if not b.isHidden()][-1].click()
    assert len(win._queue) == 1


# ------------------------------------------------------------------------------------------------ bookmarks, resume
def test_bookmarks(win):
    win.player._mp.pos = 61_000
    assert win.add_bookmark() and not win.add_bookmark()
    assert win.bookmark_sec.section.is_expanded
    win.player._mp.pos = 0
    [b for b in win.findChildren(QPushButton, "dbPlayerBookmark") if not b.isHidden()][-1].click()
    assert win.player._mp.pos == 61_000
    [b for b in win.findChildren(QPushButton, "dbPlayerBookmarkRemove") if not b.isHidden()][-1].click()
    assert win.bookmarks.list("id1") == []


def test_resume_on_replay_but_not_for_previews(win):
    win.player._mp.pos = 600_000
    win.play(item(2), [cand(1)], headers_for=lambda u: {})
    win.play(item(1), [cand(1)], headers_for=lambda u: {})
    assert win.calls[-1].resume_ms == 600_000
    win.play(item(1), [cand(1)], headers_for=lambda u: {}, is_preview=True)
    assert win.calls[-1].resume_ms == 0


def test_default_writes_no_viewing_record(win, tmp_path):
    win.player._mp.pos = 600_000
    win.add_bookmark()
    win.close()
    names = {p.name for p in tmp_path.rglob("*") if p.is_file()}
    assert names <= {"ui_state.ini"}
    assert "ABC" not in (tmp_path / "ui_state.ini").read_text(errors="replace")
    assert "id1" not in (tmp_path / "ui_state.ini").read_text(errors="replace")


# ------------------------------------------------------------------------------------------------ context
def test_context_blocks(win):
    sent = []
    win.send_magnet_requested.connect(sent.append)
    assert win.review_sec.isHidden() and win.magnet_sec.isHidden() and win.preview_sec.isHidden()
    pix = QPixmap(400, 300)
    win.set_context(
        item(1),
        reviews=[SimpleNamespace(username="u", content="<b>内容</b>")],
        magnets=[SimpleNamespace(name="m", magnet_uri="magnet:?xt=urn:btih:" + "a" * 40)],
        preview_urls=["u1", "u2"],
        pixmap_for=lambda u: pix if u == "u1" else None,
    )
    for sec in (win.review_sec, win.magnet_sec, win.preview_sec):
        assert not sec.isHidden()
    click_target = [b for b in win.findChildren(QPushButton, "dbPlayerMagnetSend")][-1]
    click_target.click()
    assert sent and sent[0].startswith("magnet:")
    win.findChildren(QPushButton, "dbPlayerMagnetCopy")[-1].click()
    assert QApplication.clipboard().text() == sent[0]


def test_context_of_another_title_is_ignored(win):
    win.set_context(item(2), reviews=[SimpleNamespace(username="u", content="c")])
    assert win.review_sec.isHidden()


def test_panel_sections_toggle(win):
    win.resize(1200, 700)
    QApplication.processEvents()
    for name, sec in (("dbPlayerSecQueue", win.queue_sec), ("dbPlayerSecBookmarks", win.bookmark_sec)):
        before = sec.section.is_expanded
        click(win, name)
        assert sec.section.is_expanded is not before


# ------------------------------------------------------------------------------------------------ fullscreen, pip
def test_fullscreen_and_escape(win):
    win.player.toggle_fullscreen()
    QApplication.processEvents()
    assert win.isFullScreen() and win.tool_row.isHidden() and not win.panel_shown
    win.player.fullscreen_drawer_requested.emit()
    assert win.panel_shown
    QTest.keyClick(win, Qt.Key_Escape)
    QApplication.processEvents()
    assert not win.isFullScreen() and not win.tool_row.isHidden() and win.isVisible()
    QTest.keyClick(win, Qt.Key_Escape)
    assert win.isVisible() and win._item is not None


def test_pip_toggle_restore_and_close(win, monkeypatch):
    monkeypatch.setattr(win.player, "video_sink", lambda: QObject())
    closed = []
    win.closed.connect(lambda: closed.append(1))
    win.player.pip_requested.emit()
    assert win._pip.is_active and win._pip.title_lbl.text() == "ABC-001"
    win._pip._emit_restore()
    assert not win._pip.is_active and win.isVisible()
    win.player.pip_requested.emit()
    win._pip._emit_close()
    assert closed and not win.isVisible() and win._item is None


def test_pip_without_video_says_so(make):
    w = make()
    w.player.pip_requested.emit()
    assert w._pip is None and "播放" in w.toast._last_message


def test_status_message_reaches_toast_and_owner(win):
    got = []
    win.status_message.connect(got.append)
    win.player.status_message.emit("截图已保存")
    assert got == ["截图已保存"] and win.toast._last_message == "截图已保存"


def test_screenshot_confirm_once_and_name_is_the_number(win, monkeypatch):
    asked = []

    def question(_p, _t, text, *_a):
        asked.append(text)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", question)
    assert win.player.screenshot_name_for() == "ABC-001"
    assert win._confirm_screenshot(r"C:\pics\a.png") and win._confirm_screenshot(r"C:\pics\b.png")
    assert len(asked) == 1 and "pics" in asked[0]


# ------------------------------------------------------------------------------------------------ closing
def test_close_stops_and_forgets(win):
    closed = []
    win.closed.connect(lambda: closed.append(1))
    win.enqueue(item(2))
    win.close()
    assert closed == [1] and not win.isVisible()
    assert win._item is None and not win._candidates and not win._queue
    assert win.player._cur_episode is None and win.player._cur_headers is None
    assert win.windowTitle() == "播放窗口" and win.ab.state == "none"


def test_back_to_discover_closes(win):
    win.player.back_to_discover_requested.emit()
    assert not win.isVisible()


def test_stop_and_close_does_not_emit_closed(win):
    closed = []
    win.closed.connect(lambda: closed.append(1))
    win.stop_and_close()
    assert not closed and not win.isVisible()


def test_reopen_after_close(win):
    win.close()
    assert win.play(item(3), [cand(1)], headers_for=lambda u: {}) and win.isVisible()
    assert [q.vod_id for q in win._queue] == ["id3"]


def test_geometry_and_ontop_are_remembered(make):
    w = make()
    w.play(item(1), [cand(1)], headers_for=lambda u: {})
    w.resize(780, 560)
    w.set_on_top(True)
    w.close()
    w2 = make()
    assert w2.on_top and w2.ontop_btn.isChecked()
    assert (w2.width(), w2.height()) == (780, 560)


def test_open_close_20_times_leaves_nothing(make, qapp):
    base_threads = threading.active_count()
    for i in range(20):
        w = make()
        w.play(item(i), [cand(1)], headers_for=lambda u: {})
        qapp.processEvents()
        w.close()
        w.shutdown()
        w.shutdown()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()
    assert threading.active_count() <= base_threads + 1
    assert not [w for w in qapp.topLevelWidgets() if w.objectName() == "dbPlayerWindow"]
    assert not [w for w in qapp.topLevelWidgets() if type(w).__name__ == "MiniPiPWindow" and w.isVisible()]
