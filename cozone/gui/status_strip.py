"""The status bar's v0.17 parts (main window): why nothing downloads, 「需要处理 N ›」 and 「通知 N」.

The status bar keeps v0.16's two labels - ``status_label`` 「运行 N · 排队 N（批量另有 M） · 速度」 on the left, the
elided ``state_label`` on the right, the full ``status_text`` as their tooltip.  Added:

* ``reason_label`` right after the counts, in the normal text colour: while tasks are queued and none runs, the reason
  (「Instagram 休息至 12:32（节奏保护）」「Instagram 已暂停（右键平台芯片继续）」「Instagram 冷却至 14:32」
  「等待下载时段 02:00–07:00」「队列已暂停」) - :func:`idle_reason`, from the scheduler's ``platform_states``;
* ``attention_btn`` 「需要处理 N ›」 (a link; a click is a click on the 需要处理 filter chip), hidden at 0;
* ``notice_btn`` 「通知 N」 at the far right: N notices since the history was last looked at (grey 「通知」 at 0);
  a click opens the history (time, ×N, a click copies) with 「全部标为已读」 and 「清空」.
"""
from __future__ import annotations

import time
from typing import Iterable, Optional

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QLabel, QMenu, QSizePolicy, QToolButton

from ..core import platforms as PF
from ..core import task_display as TD
from ..core.task_state import PAUSED, QUEUED, RUNNING

REASON_QUEUE = "队列已暂停"
REASON_TEXTS = {
    "paused": "{label} 已暂停（右键平台芯片继续）",
    "rest": "{label} 休息至 {clock}（节奏保护）",
    "cooldown": "{label} 冷却至 {clock}",
    "held": "{label} 等待验证（右键任务「处理验证」）",
    "window": "等待下载时段 {start}–{end}",
    "full": "{label} 同时下载数已满",
}
REASON_FALLBACKS = {"rest": "{label} 休息中（节奏保护）", "cooldown": "{label} 冷却中", "window": "等待下载时段"}
REASON_RETRY = "自动重试于 {clock}"
REASON_LOCAL = {"disk": "等待磁盘空间", "root": "等待下载目录", "net": "等待网络恢复"}
REASON_MAX = 2                    # reasons shown; more end in 「等」
ATTENTION_TEXT = "需要处理 {n} ›"
ATTENTION_TIP = "{n} 个任务需要处理（失败、需要登录 / 验证、不完整或部分失败）：点一下只看它们"
NOTICES_TEXT = "通知 {n}"
NOTICES_NONE = "通知"
NOTICES_TIP = "最近的通知（{n} 条新的）：点开查看，点一条复制"
NOTICES_TIP_NONE = "最近的通知：点开查看，点一条复制"
NOTICES_EMPTY = "（还没有通知）"
MARK_READ_TEXT = "全部标为已读"
CLEAR_TEXT = "清空"
MENU_LINE_MAX = 140


def _carries_login(st) -> bool:
    try:
        from ..core.login_guard import carries_login

        return bool(carries_login(st.spec))
    except Exception:  # noqa: BLE001
        return True


def _task_reason(st, states: dict, window, now: float) -> tuple[str, str]:
    """(sort key, text) of why the queued ``st`` does not start now ('' text: nothing that a status bar says)."""
    p = st.spec.platform
    label = PF.label(p)
    block, until = states.get(p, ("", None)) or ("", None)
    if block == "held" and not _carries_login(st):
        block = ""
    if block == "rest" and not TD.is_listing(st):
        block = ""
    if block in ("cooldown", "rest"):
        if until and until > now:
            return f"{block}:{p}", REASON_TEXTS[block].format(label=label, clock=TD.clock_text(until, now))
        return f"{block}:{p}", REASON_FALLBACKS[block].format(label=label)
    if block == "window":
        if window and len(window) == 2:
            return "window", REASON_TEXTS["window"].format(start=window[0], end=window[1])
        return "window", REASON_FALLBACKS["window"]
    if block in REASON_TEXTS:
        return f"{block}:{p}", REASON_TEXTS[block].format(label=label)
    wait = str(getattr(st, "local_wait", "") or "")
    if wait in REASON_LOCAL:
        return f"local:{wait}", REASON_LOCAL[wait]
    try:
        nb = float(getattr(st, "not_before", 0.0) or 0.0)
    except (TypeError, ValueError):
        nb = 0.0
    if nb > now:
        return "retry", REASON_RETRY.format(clock=TD.clock_text(nb, now))
    return "", ""


def idle_reason(tasks: Iterable, states: Optional[dict] = None, *, queue_paused: bool = False, window=None,
                now: Optional[float] = None) -> str:
    """Why nothing downloads while tasks are queued ('' while one runs or none is queued): 「队列已暂停」, else the
    reasons of the queued tasks - the most common first, at most REASON_MAX, then 「等」.  ``states``:
    ``Scheduler.platform_states()``; ``window``: (start, end) of the download window when it is on."""
    tasks = list(tasks)
    if any(getattr(t, "status", "") == RUNNING for t in tasks):
        return ""
    queued = [t for t in tasks if getattr(t, "status", "") == QUEUED]
    if not queued:
        return ""
    if queue_paused:
        return REASON_QUEUE
    now = time.time() if now is None else float(now)
    states = states or {}
    counts: dict[str, list] = {}
    for t in queued:
        try:
            key, text = _task_reason(t, states, window, now)
        except Exception:  # noqa: BLE001 - a status text never fails
            continue
        if text:
            entry = counts.setdefault(key, [0, text])
            entry[0] += 1
    if not counts:
        return ""
    ranked = sorted(counts.values(), key=lambda e: -e[0])
    texts = [e[1] for e in ranked[:REASON_MAX]]
    return "；".join(texts) + ("等" if len(ranked) > REASON_MAX else "")


def paused_reason(tasks: Iterable, states: Optional[dict] = None) -> tuple[str, str]:
    counts: dict[str, int] = {}
    for task in tasks:
        key = task.spec.platform
        if (states or {}).get(key, ("", None))[0] == "paused" and task.status in (QUEUED, PAUSED):
            counts[key] = counts.get(key, 0) + 1
    if not counts:
        return "", ""
    key = max(counts, key=counts.get)
    return key, f"{PF.label(key)} 已暂停 · {counts[key]:,} 个任务等「继续本平台」"


class _ReasonLabel(QLabel):
    activated = Signal()

    def setText(self, text):  # noqa: N802 - Qt override
        self._full_text = str(text)
        self.setAccessibleName(self._full_text)
        self._elide()

    def text(self):
        return getattr(self, "_full_text", "")

    def _elide(self):
        super().setText(self.fontMetrics().elidedText(self.text(), Qt.ElideRight, max(0, self.contentsRect().width())))

    def resizeEvent(self, event):  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._elide()

    def sizeHint(self):  # noqa: N802 - Qt override
        return QSize(min(360, self.fontMetrics().horizontalAdvance(self.text())), super().sizeHint().height())

    def minimumSizeHint(self):  # noqa: N802 - Qt override
        return QSize(0, super().minimumSizeHint().height())

    def mouseReleaseEvent(self, event):  # noqa: N802 - Qt override
        if event.button() == Qt.LeftButton:
            self.activated.emit()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):  # noqa: N802 - Qt override
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.activated.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class StatusStrip:
    """Builds and updates the three v0.17 parts on ``win``'s status bar (``win.reason_label``,
    ``win.attention_btn``, ``win.notice_btn``)."""

    def __init__(self, win, bar, notices):
        self.win = win
        self.notices = notices
        self.reason_label = _ReasonLabel()
        self._resume_key = ""
        self.reason_label.activated.connect(self._resume)
        self.reason_label.setObjectName("statusReason")
        self.reason_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.reason_label.hide()
        self.attention_btn = QToolButton()
        self.attention_btn.setObjectName("attentionLink")
        self.attention_btn.setAutoRaise(True)
        self.attention_btn.setCursor(Qt.PointingHandCursor)
        f = self.attention_btn.font()
        f.setUnderline(True)
        self.attention_btn.setFont(f)
        self.attention_btn.setStyleSheet("QToolButton#attentionLink { color: palette(link); }")
        self.attention_btn.hide()
        self.notice_btn = QToolButton()
        self.notice_btn.setObjectName("noticesButton")
        self.notice_btn.setAutoRaise(True)
        self.notice_btn.setPopupMode(QToolButton.InstantPopup)
        self.notice_btn.setCursor(Qt.PointingHandCursor)
        self.notice_menu = QMenu(self.notice_btn)
        self.notice_menu.setToolTipsVisible(True)
        self.notice_menu.aboutToShow.connect(self.fill_menu)
        self.notice_menu.aboutToHide.connect(self._looked)
        self.notice_btn.setMenu(self.notice_menu)
        bar.addWidget(self.reason_label, 1)
        bar.addPermanentWidget(self.attention_btn)
        bar.addPermanentWidget(self.notice_btn)
        notices.history_changed.connect(self.update_notices)
        self._attention_n = -1
        self.update_notices()

    # ------------------------------------------------------------ the reason
    def set_reason(self, text: str, platform: str = "") -> None:
        text = str(text or "")
        self._resume_key = platform
        self.reason_label.setFocusPolicy(Qt.StrongFocus if platform else Qt.NoFocus)
        self.reason_label.setCursor(Qt.PointingHandCursor if platform else Qt.ArrowCursor)
        font = self.reason_label.font()
        font.setUnderline(bool(platform))
        self.reason_label.setFont(font)
        if self.reason_label.text() != text:
            self.reason_label.setText(text)
            self.reason_label.setToolTip(text)
        self.reason_label.setVisible(bool(text))

    def _resume(self):
        resume = getattr(self.win, "_resume_platform", None)
        if self._resume_key and callable(resume):
            resume(self._resume_key)

    # ------------------------------------------------------------ 需要处理 N ›
    def set_attention(self, n: int) -> None:
        n = max(0, int(n or 0))
        if n == self._attention_n:
            return
        self._attention_n = n
        self.attention_btn.setText(ATTENTION_TEXT.format(n=f"{n:,}"))
        self.attention_btn.setToolTip(ATTENTION_TIP.format(n=f"{n:,}"))
        self.attention_btn.setVisible(n > 0)

    # ------------------------------------------------------------ 通知 N
    def update_notices(self) -> None:
        try:
            n = self.notices.unread()
        except Exception:  # noqa: BLE001
            n = 0
        text = NOTICES_TEXT.format(n=n) if n else NOTICES_NONE
        if self.notice_btn.text() != text:
            self.notice_btn.setText(text)
        self.notice_btn.setToolTip(NOTICES_TIP.format(n=n) if n else NOTICES_TIP_NONE)
        self.notice_btn.setForegroundRole(QPalette.ButtonText if n else QPalette.PlaceholderText)
        if self.notice_btn.property("unread") != bool(n):
            self.notice_btn.setProperty("unread", bool(n))
            self.notice_btn.style().unpolish(self.notice_btn)
            self.notice_btn.style().polish(self.notice_btn)

    def fill_menu(self) -> None:
        """The history (newest first; a click copies an entry), 「全部标为已读」 and 「清空」."""
        m = self.notice_menu
        m.clear()
        lines = self.notices.all_lines()
        for line in lines:
            short = line[:MENU_LINE_MAX] + ("…" if len(line) > MENU_LINE_MAX else "")
            a = m.addAction(short, lambda line=line: self.notices._copy(line))
            a.setToolTip(line + "\n（点击复制这条通知）")
        if not lines:
            m.addAction(NOTICES_EMPTY).setEnabled(False)
        m.addSeparator()
        a = m.addAction(MARK_READ_TEXT, self.notices.mark_read)
        a.setEnabled(bool(self.notices.unread()))
        a = m.addAction(CLEAR_TEXT, self.notices.clear_history)
        a.setEnabled(bool(lines))

    def _looked(self) -> None:
        if self.notices.unread():
            self.notices.mark_read()
