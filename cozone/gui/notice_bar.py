"""Notice area shown above the status bar.

The status bar's temporary-message area used to carry every notice (恢复了 N 个任务, 跳过重复链接,
订阅更新结果, 平台多次失败, 内核有新版本 ...) and was regularly squeezed to 0 px by the permanent
summary label, so notices were invisible.  :class:`NoticeBar` shows the *latest* notice with a ✕,
keeps the last :data:`HISTORY` notices in a drop-down menu (and the tooltip), and hides itself when
there is nothing to show.  Transient notices can carry a timeout; persistent ones stay until
dismissed.  It never blocks and never opens a dialog, so it is safe from any slot.

v0.11: a notice can carry clickable actions (``push(..., actions=[(label, callback)])``), shown as buttons
after the text while that notice is displayed (also when a persistent notice comes back).

v0.12: ``push(..., key=...)`` - notices with the same key are one entry in the history (latest text and time,
「×N」); entries not from today show their date; notices with an important key (core.notify_policy) are never
pushed out of the history by routine ones, and a routine persistent notice covers an important one only for a
while (the important one comes back, like after a transient notice).  An important persistent notice replaced by
another important one waits underneath (``_held``, one per key) and comes back with its buttons once the one on top
is over (``drop``, a notice of its key) or dismissed (✕): an unsolved 磁盘空间不足 keeps its 「仍然继续」 after a
network outage or a 内核有新版本 notice.

v0.17: the history is kept on disk (``attach_store``: notices.json, core.notify_policy - at most HISTORY entries, 14
days, written at most every NOTICES_WRITE_GAP_S seconds).  What an earlier run told comes back as ``restored`` (it never
mixes into ``history``, which is this run's); ``unread()`` counts the entries newer than the last look (``seen``),
``mark_read()`` / ``clear_history()`` / ``all_lines()`` serve the status bar's 「通知 N」 button.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QMenu, QSizePolicy, QToolButton, QWidget

from ..core import notify_policy as _np
from ..core.notify_policy import important_key
from .app import ui_color

HISTORY = 20
# level -> semantic colour name in gui.app.SEMANTIC_COLORS ('' = palette window-text)
LEVEL_COLORS = {"info": "", "warn": "warn", "error": "error"}
MAX_ACTIONS = 3
ROUTINE_OVER_IMPORTANT_MS = 15_000     # a routine persistent notice shown over an important one, then it returns


class _Entry(tuple):
    """A history entry: ``(unix time, title, text, level)`` like before, plus ``key`` / ``count`` / ``counted``."""
    key: str = ""
    count: int = 1
    counted: bool = True          # False: the text carries the count itself (no 「×N」)


def _entry(ts: float, title: str, text: str, level: str, key: str = "", count: int = 1,
           counted: bool = True) -> _Entry:
    e = _Entry((ts, title, text, level))
    e.key, e.count, e.counted = key, count, counted
    return e


def _clean_actions(actions) -> list[tuple[str, Callable]]:
    out = []
    for a in actions or ():
        try:
            label, cb = a
        except (TypeError, ValueError):
            continue
        if label and callable(cb):
            out.append((str(label), cb))
    return out[:MAX_ACTIONS]


def level_color(level: str) -> QColor:
    """Theme-aware text colour of a notice level (invalid QColor for info = plain palette text)."""
    name = LEVEL_COLORS.get(level, "")
    return ui_color(name) if name else QColor()


class NoticeBar(QFrame):
    """One-line notice with dismiss button and a history drop-down."""

    dismissed = Signal()          # the user clicked ✕ (or clear() was called)
    history_changed = Signal()    # v0.17: an entry came / changed, the history was read or cleared

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("noticeBar")
        self.setFrameShape(QFrame.StyledPanel)
        self.history: list[tuple[float, str, str, str]] = []     # (unix time, title, text, level)
        self.clock: Callable[[], float] = time.time               # (tests: a fake clock)
        self._current: str = ""
        # the latest *persistent* notice (timeout_ms == 0): a transient one may cover it for a few seconds,
        # but when that expires the persistent one comes back instead of the bar going blank
        self._sticky: tuple[str, str, list] | None = None         # (shown text, level, actions)
        self._sticky_key = ""                                     # its key (v0.12)
        # important persistent notices another important one replaced, oldest first: (key, (shown, level, actions))
        self._held: list[tuple[str, tuple]] = []
        self._timer = QTimer(self, singleShot=True, timeout=self._expire)
        # v0.17 the history on disk (attach_store): what earlier runs told, the last look, the write timer
        self.restored: list[_Entry] = []
        self.seen = 0.0
        self._store: Path | None = None
        self._store_dirty = False
        self._store_readonly = False
        self._store_at = 0.0                                      # time.monotonic() of the last write
        self.store_writes = 0                                     # (tests: how many times the file was written)
        self._store_timer = QTimer(self, singleShot=True, timeout=self.flush)
        self.action_buttons: list[QToolButton] = []               # the shown notice's actions (v0.11)
        self._detail_actions = ()
        self._details_dialog = None
        self.actions_box = QWidget()
        self.actions_box.setMaximumWidth(520)
        self._actions_lay = QHBoxLayout(self.actions_box)
        self._actions_lay.setContentsMargins(0, 0, 0, 0)
        self._actions_lay.setSpacing(4)
        self.actions_box.hide()

        self.icon = QLabel("ℹ")
        self.icon.setFixedWidth(22)      # the ⚠ glyph is 18 px wide at the default font
        self.label = QLabel("")
        self.label.setTextFormat(Qt.PlainText)
        self.label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        # the label must never widen the window: it is elided to the space available
        self.label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.label.setMinimumWidth(0)
        self.history_btn = QToolButton()
        self.history_btn.setAutoRaise(True)
        self.history_btn.setPopupMode(QToolButton.InstantPopup)
        self.history_btn.setToolTip("最近的通知")
        self.history_menu = QMenu(self.history_btn)
        self.history_menu.setToolTipsVisible(True)    # the full text of a long entry (QMenu hides tooltips by default)
        self.history_btn.setMenu(self.history_menu)
        self.close_btn = QToolButton()
        self.close_btn.setAutoRaise(True)
        self.close_btn.setText("✕")
        self.close_btn.setToolTip("关闭这条通知")
        self.close_btn.clicked.connect(self.clear)
        self.details_button = QToolButton()
        self.details_button.setText("展开")
        self.details_button.setAccessibleName("阅读完整通知和操作")
        self.details_button.setToolTip("阅读完整文字和这条通知的操作")
        self.details_button.setAutoRaise(True)
        self.details_button.hide()
        self.details_button.clicked.connect(self.show_details)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 2, 4, 2)
        lay.setSpacing(6)
        lay.addWidget(self.icon)
        lay.addWidget(self.label, 1)
        lay.addWidget(self.actions_box)
        lay.addWidget(self.details_button)
        lay.addWidget(self.history_btn)
        lay.addWidget(self.close_btn)
        self.hide()

    # ------------------------------------------------------------------ API
    @property
    def current(self) -> str:
        """Text of the notice currently shown ('' when hidden)."""
        return self._current

    @property
    def action_labels(self) -> list[str]:
        """Labels of the actions of the notice currently shown."""
        return [b.text() for b in self.action_buttons]

    def trigger_action(self, i: int = 0) -> bool:
        """Click action ``i`` of the shown notice (tests / keyboard).  False when there is none."""
        if 0 <= i < len(self.action_buttons):
            self.action_buttons[i].click()
            return True
        return False

    def push(self, text: str, title: str = "", level: str = "info", timeout_ms: int = 0,
             actions=None, key: str = "", counted: bool = True) -> None:
        """Show ``text`` (prefixed with ``title：`` when given); ``timeout_ms > 0`` hides it again
        automatically, 0 keeps it until dismissed.  Every notice is kept in the history.  ``actions``:
        ``[(label, callback)]`` shown as buttons while this notice is displayed.

        v0.12 ``key``: an earlier entry with the same key is replaced (moved to the end with the new text and
        time, its count + 1, shown as 「×N」 unless ``counted`` is False; after such an entry a counted notice starts
        again at 1); a persistent notice with the key of
        the one waiting behind a transient notice supersedes it.  Important keys stay in the history and are
        covered by a routine persistent notice for ROUTINE_OVER_IMPORTANT_MS only."""
        text = str(text or "").strip()
        if not text:
            return
        key = str(key or "")
        shown = f"{title}：{text}" if title else text
        count = 1
        if key:
            for i in range(len(self.history) - 1, -1, -1):
                if getattr(self.history[i], "key", "") == key:
                    # (an entry that carried its own text -- 「下载内核已更换版本」 -- ended the earlier ones: a counted
                    # notice after it counts anew)
                    fresh = counted and not getattr(self.history[i], "counted", True)
                    count = 1 if fresh else int(getattr(self.history[i], "count", 1) or 1) + 1
                    del self.history[i]
                    break
        ts = self._now()
        if ts <= self.seen:
            ts = self.seen + 0.001          # (v0.17: told after the last look, in the same clock tick: new)
        self.history.append(_entry(ts, title, text, level, key, count, counted))
        self._trim()
        level = level if level in LEVEL_COLORS else "info"
        acts = _clean_actions(actions)
        if key and key == self._sticky_key:
            self._sticky, self._sticky_key = None, ""          # superseded by this one
        if key:
            self._held = [h for h in self._held if h[0] != key]     # (so is one of its key waiting underneath)
        over = (timeout_ms <= 0 and not important_key(key) and self._sticky is not None
                and important_key(self._sticky_key))
        if timeout_ms <= 0 and not over:
            if self._sticky is not None and important_key(self._sticky_key) and important_key(key):
                self._held.append((self._sticky_key, self._sticky))     # unsolved: it waits underneath
            self._sticky, self._sticky_key = (shown, level, acts), key
        self._promote()                                      # (superseded: one waiting underneath comes back after it)
        self._display(shown, level, acts)
        self._timer.stop()
        wait = timeout_ms if timeout_ms > 0 else (ROUTINE_OVER_IMPORTANT_MS if over else 0)
        if wait > 0:
            self._timer.start(int(wait))
        self._refresh_history()
        self.show()
        self._relayout()

    def _now(self) -> float:
        try:
            return float(self.clock())
        except Exception:  # noqa: BLE001 - a broken test clock never breaks a notice
            return time.time()

    def _trim(self) -> None:
        """At most HISTORY entries: the oldest routine one goes first, an important one only when nothing else
        is left to drop."""
        while len(self.history) > HISTORY:
            for i, e in enumerate(self.history):
                if not important_key(getattr(e, "key", "")):
                    del self.history[i]
                    break
            else:
                del self.history[0]

    def count_of(self, key: str) -> int:
        """How many notices the history entry of ``key`` stands for (0 = none)."""
        for e in self.history:
            if key and getattr(e, "key", "") == key:
                return int(getattr(e, "count", 1) or 1)
        return 0

    def history_lines(self) -> list[str]:
        """The history as shown in the menu, newest first: 「HH:MM  标题：文字 ×N」 (「MM-DD HH:MM」 when not today)."""
        today = time.localtime(self._now())[:3]
        out = []
        for e in reversed(self.history):
            ts, title, text, _ = e[:4]
            lt = time.localtime(ts)
            stamp = time.strftime("%H:%M" if lt[:3] == today else "%m-%d %H:%M", lt)
            n = int(getattr(e, "count", 1) or 1)
            more = f" ×{n}" if n > 1 and getattr(e, "counted", True) else ""
            out.append(f"{stamp}  {title + '：' if title else ''}{text}{more}")
        return out

    def _display(self, shown: str, level: str, actions=()) -> None:
        self._current = shown
        self._full_text = shown
        self._level = level
        self.icon.setText({"warn": "⚠", "error": "❌"}.get(level, "ℹ"))
        self._apply_level_color()
        self.label.setToolTip(shown)
        self._set_actions(actions)

    def _set_actions(self, actions) -> None:
        self._detail_actions = tuple(actions or ())
        for b in self.action_buttons:
            self._actions_lay.removeWidget(b)
            b.hide()
            b.deleteLater()
        self.action_buttons = []
        for label, cb in actions or ():
            b = QToolButton(self.actions_box)
            b.setText(label)
            b.setAutoRaise(True)
            b.setCursor(Qt.PointingHandCursor)
            f = b.font()
            f.setUnderline(True)
            b.setFont(f)
            b.clicked.connect(lambda _=False, cb=cb: self._run_action(cb))
            self._actions_lay.addWidget(b)
            self.action_buttons.append(b)
        self.actions_box.setVisible(bool(self.action_buttons))

    def show_details(self):
        """Freeze this notice's literal text and callbacks; later notices cannot rebind them."""
        text = getattr(self, "_full_text", "")
        if not text:
            return None
        from .notice_details import NoticeDetailsDialog

        if self._details_dialog is not None:
            self._details_dialog.close()
        dialog = NoticeDetailsDialog(text, self._detail_actions, self._run_action, self.window())
        self._details_dialog = dialog

        def finished(_result):
            if self._details_dialog is dialog:
                self._details_dialog = None

        dialog.finished.connect(finished)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        dialog.text.setFocus()
        return dialog

    @staticmethod
    def _run_action(cb) -> None:
        try:
            cb()
        except Exception:  # noqa: BLE001 - a notice action must never break the window
            logging.getLogger("cozone.gui").exception("通知里的操作失败")

    @property
    def sticky(self) -> str:
        """Text of the persistent notice that returns when a transient one expires ('' when none)."""
        return self._sticky[0] if self._sticky else ""

    @property
    def held_keys(self) -> list[str]:
        """Keys of the important persistent notices waiting underneath the sticky one, oldest first."""
        return [k for k, _s in self._held]

    def _promote(self) -> None:
        """No persistent notice left on top: the newest important one waiting underneath is it again."""
        if self._sticky is None and self._held:
            self._sticky_key, self._sticky = self._held.pop()

    def retext(self, key: str, text: str, title: str = "") -> bool:
        """v0.12: the problem ``key`` is told differently now (the same problem in another form): its history entry
        takes ``text`` (its time, count and level stay), and so does its persistent notice - on the bar, behind a short
        notice or waiting underneath another one - with its buttons.  No new entry; a notice that is over or was
        dismissed stays so.  False when ``key`` has no history entry."""
        text = str(text or "").strip()
        if not key or not text:
            return False
        for i in range(len(self.history) - 1, -1, -1):
            e = self.history[i]
            if getattr(e, "key", "") == key:
                self.history[i] = _entry(e[0], title, text, e[3], key, getattr(e, "count", 1),
                                         getattr(e, "counted", True))
                break
        else:
            return False
        shown = f"{title}：{text}" if title else text
        if self._sticky is not None and self._sticky_key == key:
            old = self._sticky[0]
            self._sticky = (shown, self._sticky[1], self._sticky[2])
            if self._current == old:
                self._display(*self._sticky)
                self._relayout()
        self._held = [(k, (shown, s[1], s[2]) if k == key else s) for k, s in self._held]
        self._refresh_history()
        return True

    def drop(self, key: str) -> bool:
        """v0.12: the problem ``key`` is over: its persistent notice neither stays on the bar nor comes back after
        another notice (the history keeps it); one waiting underneath it comes back.  True when there was one."""
        if not key:
            return False
        if key in self.held_keys:
            self._held = [h for h in self._held if h[0] != key]
            return True
        if key != self._sticky_key or self._sticky is None:
            return False
        shown = self._sticky[0]
        self._sticky, self._sticky_key = None, ""
        self._promote()
        if self._current == shown and not self._timer.isActive():
            self._expire()                          # (it was on the bar: the one underneath comes back, or it hides)
        return True

    def clear(self) -> None:
        """Hide the current notice (the history is kept).  ✕ also dismisses a routine persistent notice behind a
        transient one: the user asked for the bar to go away.  v0.12: an important one is dismissed only when it is
        the notice shown (a short one over it goes, it stays); then the one waiting underneath it comes back."""
        self._timer.stop()
        had = bool(self._current)
        covered = self._sticky is not None and self._current != self._sticky[0]
        if not (covered and important_key(self._sticky_key)):
            self._sticky, self._sticky_key = None, ""
            self._promote()
        self._current = ""
        if self._sticky is not None:
            self._display(*self._sticky)
            self.show()
            self._relayout()
        else:
            self.label.setText("")
            self.label.setToolTip("")
            self._set_actions(())
            self.hide()
        if had:
            self.dismissed.emit()

    def texts(self) -> list[str]:
        """History texts, oldest first (title included)."""
        return [f"{t}：{x}" if t else x for _, t, x, _ in self.history]

    # ------------------------------------------------------------------ internals
    @property
    def level(self) -> str:
        return getattr(self, "_level", "info")

    def _apply_level_color(self) -> None:
        """Label colour from the theme table (re-run on every palette change so dark mode stays readable)."""
        c = level_color(self.level)
        self.label.setStyleSheet(f"color: {c.name()}" if c.isValid() else "")

    def changeEvent(self, e) -> None:  # noqa: N802
        super().changeEvent(e)
        if e.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange, QEvent.StyleChange):
            self._apply_level_color()

    def _expire(self) -> None:
        """A transient notice timed out: show the persistent one it covered again, else hide the bar."""
        if self._sticky is not None:
            self._display(*self._sticky)
            self._relayout()
            return
        self._current = ""
        self.label.setText("")
        self._set_actions(())
        self.hide()

    @staticmethod
    def _copy(text: str) -> None:
        from PySide6.QtGui import QGuiApplication

        QGuiApplication.clipboard().setText(text)

    def _refresh_history(self) -> None:
        self._changed()
        self.history_menu.clear()
        n = len(self.history)
        self.history_btn.setText(f"{n} 条" if n > 1 else "")
        self.history_btn.setVisible(n > 1)
        lines = self.history_lines()
        for line in lines:
            # clickable (enabled: read by screen readers, not greyed out); a click copies the entry
            a = self.history_menu.addAction(line[:140] + ("…" if len(line) > 140 else ""),
                                            lambda line=line: self._copy(line))
            a.setToolTip(line + "\n（点击复制这条通知）")
        self.history_btn.setToolTip("\n".join(lines) or "最近的通知")

    def _relayout(self) -> None:
        full = getattr(self, "_full_text", "")
        if not full:
            return
        margins = self.layout().contentsMargins()
        fixed = (margins.left() + margins.right() + self.icon.width()
                 + self.close_btn.sizeHint().width() + 5 * self.layout().spacing())
        if not self.history_btn.isHidden():
            fixed += self.history_btn.sizeHint().width()
        expanded_width = self.details_button.sizeHint().width()
        action_width = self._actions_lay.sizeHint().width() if self.action_buttons else 0
        collapsed = action_width > max(0, self.width() - fixed - expanded_width - 140)
        self.actions_box.setVisible(bool(self.action_buttons) and not collapsed)
        width = max(40, self.width() - fixed - expanded_width - (0 if collapsed else action_width))
        elided = self.label.fontMetrics().elidedText(full, Qt.ElideRight, width)
        self.details_button.setVisible(collapsed or elided != full)
        self.label.setText(elided)

    def resizeEvent(self, e) -> None:  # noqa: N802
        super().resizeEvent(e)
        self._relayout()

    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        QTimer.singleShot(0, self, self._relayout)

    # ------------------------------------------------------------ v0.17 the history on disk, read / unread
    def _changed(self) -> None:
        """The history changed: written to disk at most every NOTICES_WRITE_GAP_S seconds; the 「通知 N」 count
        follows."""
        if self._store is not None and not self._store_readonly:
            self._store_dirty = True
            if not self._store_timer.isActive():
                gap = _np.NOTICES_WRITE_GAP_S - (time.monotonic() - self._store_at)
                self._store_timer.start(max(0, int(gap * 1000)))
        self.history_changed.emit()

    def attach_store(self, path=None) -> None:
        """Keep the history in ``path`` (default notices.json): what it holds comes back as ``restored`` (with the
        last look), later changes are written to it.  A damaged file is set aside and ignored; one another program
        holds is left alone and never written in this run."""
        from ..core import durable

        f = Path(path) if path is not None else _np.notices_file()
        self._store = f
        try:
            res = durable.read_json(f, expect=dict, retries=durable.GUI_RETRIES, max_wait=durable.GUI_MAX_WAIT)
        except Exception:  # noqa: BLE001 - the history of earlier runs is a convenience
            logging.getLogger("cozone.gui").exception("读取通知历史失败")
            return
        if res.source == "locked":
            self._store_readonly = True
            return
        if res.source not in ("main", "bak"):
            return
        entries, seen = _np.parse_notices(res.data, self._now())
        self.restored = [_entry(e["t"], e["title"], e["text"], e["level"], e["key"], e["count"]) for e in entries]
        self.seen = seen
        self.history_changed.emit()

    def all_entries(self) -> list:
        """The history of this run and the earlier ones (``restored``) together, oldest first: an earlier entry of a
        key this run told again is left out; at most HISTORY, trimmed like ``history``."""
        keys = {getattr(e, "key", "") for e in self.history if getattr(e, "key", "")}
        out = [e for e in self.restored if not (getattr(e, "key", "") and getattr(e, "key", "") in keys)]
        out = sorted(out, key=lambda e: e[0]) + list(self.history)
        while len(out) > HISTORY:
            for i, e in enumerate(out):
                if not important_key(getattr(e, "key", "")):
                    del out[i]
                    break
            else:
                del out[0]
        return out

    def all_lines(self) -> list[str]:
        """:meth:`all_entries` as the menu shows them, newest first (the format of :meth:`history_lines`)."""
        today = time.localtime(self._now())[:3]
        out = []
        for e in reversed(self.all_entries()):
            ts, title, text, _ = e[:4]
            lt = time.localtime(ts)
            stamp = time.strftime("%H:%M" if lt[:3] == today else "%m-%d %H:%M", lt)
            n = int(getattr(e, "count", 1) or 1)
            more = f" ×{n}" if n > 1 and getattr(e, "counted", True) else ""
            out.append(f"{stamp}  {title + '：' if title else ''}{text}{more}")
        return out

    def unread(self) -> int:
        """How many entries came (or were told again) since the history was last looked at."""
        return sum(1 for e in self.all_entries() if e[0] > self.seen)

    def mark_read(self) -> None:
        """The history was looked at: nothing is new any more."""
        self.seen = max(self.seen, self._now())
        self._changed()

    def clear_history(self) -> None:
        """「清空」: no entry is kept (this run's and the earlier ones); the notice on the bar stays."""
        self.history = []
        self.restored = []
        self.seen = max(self.seen, self._now())
        self._refresh_history()

    def flush(self) -> bool:
        """Write the history to its file now when it changed (the exit calls this).  False when nothing was
        written."""
        self._store_timer.stop()
        if self._store is None or self._store_readonly or not self._store_dirty:
            return False
        from ..core.settings import atomic_write_text

        # (an entry whose text carries its own count - counted=False - is kept as one notice: the file has no counted
        # flag (contract C9), and a restored entry reads 「×N」 for a count over 1)
        rows = [{"t": e[0], "title": e[1], "text": e[2], "level": e[3], "key": getattr(e, "key", ""),
                 "count": int(getattr(e, "count", 1) or 1) if getattr(e, "counted", True) else 1}
                for e in self.all_entries()]
        doc = _np.notices_doc(rows, self.seen, self._now(), HISTORY)
        self._store_at = time.monotonic()
        try:
            atomic_write_text(self._store, json.dumps(doc, ensure_ascii=False, indent=1))
        except OSError:
            logging.getLogger("cozone.gui").warning("通知历史没能写入 %s", self._store.name)
            self._store_timer.start(max(1000, int(_np.NOTICES_WRITE_GAP_S * 1000)))
            return False
        self._store_dirty = False
        self.store_writes += 1
        return True


def latest(bar: NoticeBar | None) -> str:
    """Current notice text of ``bar`` ('' when None / hidden); convenience for tests."""
    return bar.current if bar is not None else ""
