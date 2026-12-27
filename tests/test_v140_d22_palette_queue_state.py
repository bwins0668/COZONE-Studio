"""v1.4.0 D22 suite: Empty-queue pause banner guard, Command Palette unified v1.4.0 video shortcuts & dialog deleteLater hygiene."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QDialog, QMenu, QWidget

from cozone.core import settings as settings_mod
from cozone.core.models import TaskSpec
from cozone.core.settings import Settings, tasks_file
from cozone.core.task_state import CANCELED, DONE, FAILED, PAUSED, QUEUED, RUNNING, TaskState
from cozone.gui.studio import page_transfers as PT
from cozone.gui.studio import widgets_palette as WP
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme, wcag_contrast_ratio
from cozone.gui.studio.widgets_palette import (
    GlobalCommandPalette,
    UNIFIED_VIDEO_SHORTCUTS,
    UNIFIED_VIDEO_SHORTCUT_HINT,
    build_default_window_commands,
    sync_video_shortcut_hint,
)
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers

qt_helpers.silence_message_boxes(PT)

REPO_ROOT = Path(__file__).resolve().parents[1]
OWNED_FILES = (
    "cozone/gui/studio/page_transfers.py",
    "cozone/gui/studio/widgets_palette.py",
)


@pytest.fixture(scope="module", autouse=True)
def app(request) -> QApplication:
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 6) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    for _ in range(ticks):
        app_inst.processEvents()


def _make_win(app_inst: QApplication, tmp_path: Path, *, theme: str = "obsidian") -> StudioWindow:
    out = tmp_path / f"downloads_{theme}"
    out.mkdir(parents=True, exist_ok=True)
    tf = tasks_file()
    if tf.exists():
        tf.unlink(missing_ok=True)
    s = Settings.load()
    s.out_dir = str(out)
    s.theme = theme
    s.studio_accent = "cobalt"
    s.check_updates = False
    s.auto_update_kernel = False
    s.watch_clipboard = False
    s.minimize_to_tray = False
    s.restore_tasks = False
    w = StudioWindow(s)
    if w.page_cinema is not None:
        w.page_cinema._init_load_timer.stop()
    w.resize(1260, 830)
    w.show()
    _flush(app_inst, 8)
    return w


def _close_win(app_inst: QApplication, w: StudioWindow) -> None:
    w.shutdown()
    w.close()
    w.deleteLater()
    _flush(app_inst, 8)
    qt_helpers.flush_deferred_deletes()


def _make_task(tid: str, *, status: str = QUEUED, platform: str = "baidu", out_dir: str = ".") -> TaskState:
    return TaskState(
        TaskSpec(
            id=tid,
            platform=platform,
            kind="single",
            url=f"https://pan.baidu.com/s/{tid}",
            out_dir=out_dir,
        ),
        status=status,
        cur_name=f"sample_{tid}.mp4",
    )


# ==============================================================================
# 1. Static Hygiene: 0 bare except-pass, 0 hardcoded #hex, LF-only, tooltip <= 20
# ==============================================================================


def test_d22_owned_files_static_hygiene() -> None:
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for rel in OWNED_FILES:
        raw = (REPO_ROOT / rel).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM forbidden in {rel}"
        assert b"\r" not in raw, f"CRLF forbidden in {rel}"
        src = raw.decode("utf-8")
        tree = ast.parse(src, filename=rel)

        # Zero bare except / except Exception: pass
        bad_except: list[int] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                is_bare_or_exc = node.type is None or (
                    isinstance(node.type, ast.Name) and node.type.id == "Exception"
                )
                is_pass = len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
                if is_bare_or_exc and is_pass:
                    bad_except.append(node.lineno)
        assert bad_except == [], f"Bare except Exception: pass in {rel}: {bad_except}"

        # Zero hardcoded #RRGGBB hex literals (ignoring Qt #objectName selectors)
        bad_hex: list[str] = []
        for m in hex_re.finditer(src):
            prefix = src[max(0, m.start() - 12) : m.start()]
            if prefix.endswith(("QLabel", "QWidget", "QFrame", "QPushButton")):
                continue
            bad_hex.append(m.group(0))
        assert bad_hex == [], f"Hardcoded #hex literal in {rel}: {bad_hex}"

        # Every setToolTip literal <= 20 non-whitespace chars
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "setToolTip"
                and node.args
                and isinstance(node.args[-1], ast.Constant)
                and isinstance(node.args[-1].value, str)
            ):
                compact = re.sub(r"\s+", "", node.args[-1].value)
                assert len(compact) <= 20, f"{rel}:L{node.lineno} tooltip > 20 chars: {node.args[-1].value!r}"


# ==============================================================================
# 2. TransfersPage Empty-Queue Pause Banner State Fix
# ==============================================================================


def test_transfers_empty_queue_never_shows_false_pause_banner(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path / "app_cfg")
    w = _make_win(app, tmp_path, theme="obsidian")
    try:
        w.switch_page("transfers")
        page = w.page_transfers
        sched = w.host.sched
        monkeypatch.setattr(sched, "_start_task_thread", lambda *_a, **_kw: None)

        # 1) Empty queue + global set_paused(True) / pause_queue_dispatch() / pause_all() / pause_platform()
        sched.tasks = {}
        for trigger in (
            lambda: sched.set_paused(True),
            lambda: sched.pause_queue_dispatch(),
            lambda: sched.pause_all(),
            lambda: sched.pause_platform("baidu"),
        ):
            trigger()
            page.refresh()
            _flush(app, 4)
            assert page.pause_banner.isHidden(), "Empty queue must never show pause_banner"
            assert not page.pause_banner.isVisible()
            assert page._pause_lbl.text() == ""
            assert "队列已暂停，可继续" not in page._pause_lbl.text()
            assert page.queue_stack.currentWidget() is page.queue_empty_state

        sched.resume_platform("baidu")
        sched.resume_all()

        # 2) Terminal-only tasks (DONE / FAILED / CANCELED) with queued == 0 and running == 0
        out_dir = str(w.host.s.out_dir)
        sched.tasks = {
            "t_done": _make_task("t_done", status=DONE, out_dir=out_dir),
            "t_fail": _make_task("t_fail", status=FAILED, out_dir=out_dir),
            "t_cancel": _make_task("t_cancel", status=CANCELED, out_dir=out_dir),
        }
        sched.set_paused(True)
        page.refresh()
        _flush(app, 4)
        assert page.pause_banner.isHidden()
        assert page._pause_lbl.text() == ""

        # 3) Individually paused task + queue_only global pause (global_aff == 0) must not show global pause banner
        sched.tasks = {"t_indiv": _make_task("t_indiv", status=PAUSED, out_dir=out_dir)}
        sched.pause_queue_dispatch()
        page.refresh()
        _flush(app, 4)
        assert page.pause_banner.isHidden()
        assert page._pause_lbl.text() == ""

        # 4) Active queued task + paused scheduler -> pause_banner MUST appear
        t_q = _make_task("t_q1", status=QUEUED, out_dir=out_dir)
        sched.tasks = {t_q.id: t_q}
        sched.set_paused(True)
        page.refresh()
        _flush(app, 4)
        assert page.pause_banner.isVisible()
        assert "排队调度已暂停" in page._pause_lbl.text()
        assert "1" in page._pause_lbl.text()

        # 5) Removing the last queued task while scheduler stays paused immediately hides pause_banner
        sched.tasks = {}
        page.refresh()
        _flush(app, 4)
        assert sched.paused is True
        assert page.pause_banner.isHidden()
        assert page._pause_lbl.text() == ""

        # 6) Running task + queue_only pause -> pause_banner MUST appear
        t_r = _make_task("t_r1", status=RUNNING, out_dir=out_dir)
        sched.tasks = {t_r.id: t_r}
        sched.pause_queue_dispatch()
        page.refresh()
        _flush(app, 4)
        assert page.pause_banner.isVisible()
        assert "运行中" in page._pause_lbl.text()

        # 7) Platform pause with an affected baidu task shows banner; removing task clears it
        sched.resume_all()
        t_bd = _make_task("t_bd1", status=PAUSED, platform="baidu", out_dir=out_dir)
        sched.tasks = {t_bd.id: t_bd}
        sched.pause_platform("baidu")
        page.refresh()
        _flush(app, 4)
        assert page.pause_banner.isVisible()
        assert "已暂停平台" in page._pause_lbl.text()

        sched.tasks = {}
        page.refresh()
        _flush(app, 4)
        assert page.pause_banner.isHidden()
        assert page._pause_lbl.text() == ""
    finally:
        _close_win(app, w)


# ==============================================================================
# 3. Dialog & Menu deleteLater() Hygiene (TransfersPage & GlobalCommandPalette)
# ==============================================================================


def test_transfers_page_context_menu_and_dialogs_enforce_delete_later(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path / "app_cfg")
    w = _make_win(app, tmp_path, theme="obsidian")
    try:
        w.switch_page("transfers")
        page = w.page_transfers
        t1 = _make_task("t_menu1", status=QUEUED, platform="baidu", out_dir=str(w.host.s.out_dir))
        w.host.sched.tasks = {t1.id: t1}
        page.refresh()
        _flush(app, 4)

        # 1) Queue context menu sets WA_DeleteOnClose and calls deleteLater() even if exec raises
        menu_events: list[str] = []

        class _TrackedMenu(QMenu):
            def exec(self, *_a, **_kw):  # noqa: A003
                menu_events.append(f"wa={self.testAttribute(Qt.WA_DeleteOnClose)}")
                raise RuntimeError("simulated menu exec abort")

            def deleteLater(self):  # noqa: N802
                menu_events.append("deleteLater")
                super().deleteLater()

        with monkeypatch.context() as mp:
            mp.setattr(PT, "QMenu", _TrackedMenu)
            idx = page.model.index(0, 0)
            rect = page.list_view.visualRect(idx)
            with pytest.raises(RuntimeError, match="simulated menu exec abort"):
                page._on_queue_context_menu(rect.center() if not rect.isNull() else QPoint(12, 12))
        assert menu_events == ["wa=True", "deleteLater"]

        # 2) Login / Verify dialogs call deleteLater() even if exec() raises
        dlg_events: list[str] = []

        class _TrackedLoginDlg:
            def __init__(self, *_a, **_kw):
                self.result = ""

            def exec(self):  # noqa: A003
                dlg_events.append("exec")
                raise RuntimeError("simulated dialog abort")

            def deleteLater(self):  # noqa: N802
                dlg_events.append("deleteLater")

        with monkeypatch.context() as mp:
            mp.setattr(PT, "LoginBrowser", _TrackedLoginDlg)
            with pytest.raises(RuntimeError, match="simulated dialog abort"):
                page._on_row_action(t1, "login")
            assert dlg_events == ["exec", "deleteLater"]

            dlg_events.clear()
            with pytest.raises(RuntimeError, match="simulated dialog abort"):
                page._on_row_action(t1, "verify")
            assert dlg_events == ["exec", "deleteLater"]

        # 3) Persistent menus and stray child QMenu/QDialog are cleaned up on shutdown()
        stray_menu = QMenu(page)
        stray_dlg = QDialog(page)
        stray_flags: list[str] = []
        stray_menu.destroyed.connect(lambda: stray_flags.append("menu_destroyed"))
        stray_dlg.destroyed.connect(lambda: stray_flags.append("dlg_destroyed"))
        page.shutdown()
        _flush(app, 6)
        assert "menu_destroyed" in stray_flags
        assert "dlg_destroyed" in stray_flags
    finally:
        _close_win(app, w)


def test_command_palette_child_menu_and_dialog_delete_later_hygiene(app: QApplication) -> None:
    host = QWidget()
    host.resize(800, 560)
    pal = GlobalCommandPalette(host, [("测试命令", "M", lambda: None)])
    try:
        events: list[str] = []

        class _TrackedMenu(QMenu):
            def exec(self, *_a, **_kw):  # noqa: A003
                events.append(f"menu_wa={self.testAttribute(Qt.WA_DeleteOnClose)}")
                return None

            def deleteLater(self):  # noqa: N802
                events.append("menu_deleteLater")
                super().deleteLater()

        class _TrackedDialog(QDialog):
            def exec(self):  # noqa: A003
                events.append(f"dlg_wa={self.testAttribute(Qt.WA_DeleteOnClose)}")
                return int(QDialog.Rejected)

            def deleteLater(self):  # noqa: N802
                events.append("dlg_deleteLater")
                super().deleteLater()

        m = _TrackedMenu(pal)
        pal.exec_child_menu(m, QPoint(10, 10))
        d = _TrackedDialog(pal)
        assert pal.exec_child_dialog(d) == int(QDialog.Rejected)
        assert events == ["menu_wa=True", "menu_deleteLater", "dlg_wa=True", "dlg_deleteLater"]

        # Stray child menus/dialogs attached to palette are also destroyed on dismiss()
        stray_destroyed: list[str] = []
        stray_m = QMenu(pal)
        stray_d = QDialog(pal)
        stray_m.destroyed.connect(lambda: stray_destroyed.append("m"))
        stray_d.destroyed.connect(lambda: stray_destroyed.append("d"))
        pal.dismiss()
        _flush(app, 6)
        assert set(stray_destroyed) == {"m", "d"}
    finally:
        pal.close()
        pal.deleteLater()
        host.close()
        host.deleteLater()
        _flush(app, 6)


# ==============================================================================
# 4. Command Palette Unified v1.4.0 Video Shortcuts (M=静音, B=书签, X/C/Z=倍速)
# ==============================================================================


def test_command_palette_syncs_v140_video_shortcuts_and_invokes_player(app: QApplication) -> None:
    assert tuple((k, lbl) for k, lbl, _desc in UNIFIED_VIDEO_SHORTCUTS) == (
        ("M", "静音"),
        ("B", "书签"),
        ("X", "减速"),
        ("C", "加速"),
        ("Z", "重置倍速"),
    )
    assert "M 静音" in UNIFIED_VIDEO_SHORTCUT_HINT
    assert "B 书签" in UNIFIED_VIDEO_SHORTCUT_HINT
    assert "X/C/Z 倍速" in UNIFIED_VIDEO_SHORTCUT_HINT

    # Legacy shortcut hints upgrade cleanly while unrelated labels stay untouched
    assert sync_video_shortcut_hint("进度书签", "进度书签 (M)") == "B"
    assert sync_video_shortcut_hint("添加书签", "Ctrl+B") == "B"
    assert sync_video_shortcut_hint("静音切换", "静音 / 取消静音 (Shift+M)") == "M"
    assert sync_video_shortcut_hint("播放倍速", "倍速（C 切换，长按三倍速）") == "X/C/Z"
    assert sync_video_shortcut_hint("主题 · 浅色", "Alabaster") == "Alabaster"
    assert sync_video_shortcut_hint("影院", "Ctrl+Shift+1") == "Ctrl+Shift+1"

    calls: list[str] = []
    hydrated = {"page_control": 0, "page_cinema": 0, "page_live": 0}

    class _FakePlayer:
        _RATES = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0)

        def __init__(self) -> None:
            self._rate_idx = 4  # 1.5x

        def toggle_mute(self) -> None:
            calls.append("mute")

        def add_bookmark(self) -> None:
            calls.append("bookmark")

        def _step_rate(self, delta: int) -> None:
            calls.append(f"step:{delta}")
            self._rate_idx = max(0, min(len(self._RATES) - 1, self._rate_idx + delta))

        def _apply_current_rate(self) -> None:
            calls.append(f"apply:{self._RATES[self._rate_idx]}")

    class _FakeCinemaPage:
        def __init__(self) -> None:
            self.player = _FakePlayer()

    class _MockWin(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self._current_workspace = "cinema"
            self._page_cinema = _FakeCinemaPage()
            self._page_live = None

        def switch_workspace(self, ws_id: str, *, target_page: str | None = None) -> None:
            calls.append(f"ws:{ws_id}:{target_page or ''}")

        def _toggle_quick_help(self) -> None:
            calls.append("quick_help")

        @property
        def page_control(self):
            hydrated["page_control"] += 1
            return None

        @property
        def page_cinema(self):
            hydrated["page_cinema"] += 1
            return self._page_cinema

        @property
        def page_live(self):
            hydrated["page_live"] += 1
            return self._page_live

    win = _MockWin()
    try:
        cmds = build_default_window_commands(win)
        # Building commands MUST NEVER hydrate lazy @property pages
        assert hydrated == {"page_control": 0, "page_cinema": 0, "page_live": 0}

        by_label = {lbl: (hint, fn) for lbl, hint, fn in cmds}
        assert by_label["视频 · 静音 / 取消静音"][0] == "M"
        assert by_label["视频 · 添加进度书签"][0] == "B"
        assert by_label["视频 · 倍速减速"][0] == "X"
        assert by_label["视频 · 倍速加速"][0] == "C"
        assert by_label["视频 · 倍速重置 1.0x"][0] == "Z"
        assert by_label["视频 · 快捷键（M 静音 · B 书签 · X/C/Z 倍速）"][0] == "X/C/Z"

        # Invoking commands drives the active player cleanly
        by_label["视频 · 静音 / 取消静音"][1]()
        by_label["视频 · 添加进度书签"][1]()
        by_label["视频 · 倍速减速"][1]()
        by_label["视频 · 倍速加速"][1]()
        by_label["视频 · 倍速重置 1.0x"][1]()
        by_label["视频 · 快捷键（M 静音 · B 书签 · X/C/Z 倍速）"][1]()

        assert calls == ["mute", "bookmark", "step:-1", "step:1", "apply:1.0", "quick_help"]
        assert hydrated == {"page_control": 0, "page_cinema": 0, "page_live": 0}

        # Verify alias / keyword search & shortcut pill rendering in GlobalCommandPalette
        pal = GlobalCommandPalette(win, enrich_from_window=True)
        try:
            for query, expected_hint in (
                ("静音", "M"),
                ("jy", "M"),
                ("mute", "M"),
                ("书签", "B"),
                ("sq", "B"),
                ("bookmark", "B"),
                ("倍速", "X"),
                ("bs", "X"),
                ("speed", "X"),
                ("xcz", "X/C/Z"),
            ):
                pal._rebuild(query)
                _flush(app, 2)
                assert pal._entries, f"No matches for {query!r}"
                assert any(h == expected_hint for _lbl, h, _fn in pal._entries), (query, pal._entries)
                pill_texts = [
                    lbl.text() for lbl in pal._hint_labels if lbl.objectName() == "studioShortcutPill"
                ]
                assert expected_hint in pill_texts, f"{expected_hint!r} not rendered as shortcut pill for {query!r}"

            # Legacy hint registered via register() is normalized automatically
            pal.register("旧版书签", "进度书签 (M)", lambda: None)
            pal._rebuild("旧版书签")
            assert pal._entries and pal._entries[0][1] == "B"
        finally:
            pal.close()
            pal.deleteLater()
    finally:
        win.close()
        win.deleteLater()
        _flush(app, 6)


# ==============================================================================
# 5. Dual-Theme (obsidian & alabaster) WCAG >= 4.5:1 Contrast Verification
# ==============================================================================


def test_d22_transfers_and_palette_wcag_contrast_in_obsidian_and_alabaster(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_mod, "app_dir", lambda: tmp_path / "app_cfg")
    w = _make_win(app, tmp_path, theme="obsidian")
    try:
        w.switch_page("transfers")
        page = w.page_transfers
        w.host.sched.tasks = {}
        w.host.sched.set_paused(True)
        page.refresh()

        pal = w.cmd_palette
        for th in ("obsidian", "alabaster"):
            assert th in STUDIO_THEMES
            studio_theme.apply(th, app=app)
            _flush(app, 6)

            # Empty queue never shows pause banner in either theme
            assert page.pause_banner.isHidden()
            assert page._pause_lbl.text() == ""

            # TransfersPage contrast pairs >= 4.5:1
            for role, fg_hex, bg_hex in page.theme_contrast_pairs():
                assert wcag_contrast_ratio(fg_hex, bg_hex) >= 4.5, f"{th} TransfersPage {role}"

            # Command palette video shortcut pills & group headers >= 4.5:1
            pal.popup()
            pal._input.setText("视频")
            _flush(app, 6)
            assert any(h == "M" for _l, h, _f in pal._entries)
            assert any(h == "B" for _l, h, _f in pal._entries)
            assert any(h == "X/C/Z" for _l, h, _f in pal._entries)

            card_bg = QColor(studio_theme.token("card"))
            card2_bg = QColor(studio_theme.token("card2"))
            pill_fg = QColor(WP._pick_wcag_token("muted", "card2", fallback_role="text"))
            hdr_fg = QColor(WP._pick_wcag_token("muted", "card", fallback_role="text"))
            assert wcag_contrast_ratio(pill_fg, card2_bg) >= 4.5
            assert wcag_contrast_ratio(hdr_fg, card_bg) >= 4.5
            pal.dismiss()
            _flush(app, 4)
    finally:
        _close_win(app, w)
