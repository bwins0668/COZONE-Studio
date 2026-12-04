"""Presentation helpers for the 📚 已下载内容 window (gui.library_dialog).

Pure formatting / badge / label helpers split out of library_dialog.py (v0.41 C1) to make
the 3700-line dialog module smaller.  Everything here is re-exported by library_dialog, so
``library_dialog.<name>`` and every existing caller / test keep working unchanged.  The
Explorer-launch seam (``_launch_explorer`` / ``reveal_in_explorer``) and the helpers that read
library_dialog's local constants (NEW_MARK / NEW_TIP / KEPT_NOTE) stay in library_dialog.
"""
from __future__ import annotations

import os
import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QSizePolicy

from ..core.library import FILE_KINDS, KIND_LABELS
from ..core.models import PLATFORM_LABELS, Platform
from .library_previews import preview_source


def _label_platform(p: str) -> str:
    try:
        return PLATFORM_LABELS[Platform(p)]
    except ValueError:
        return p


def _fmt_date(d: str) -> str:
    return f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 and d.isdigit() else (d or "—")


def _fmt_time(ts) -> str:
    """A unix time as local ``YYYY-MM-DD HH:MM`` ('' for none)."""
    try:
        t = float(ts or 0)
    except (TypeError, ValueError):
        return ""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t > 0 else ""


def recent_since(choice: str | None, now: float | None = None) -> float | None:
    """「最近下载」: the unix time 「今天」 (local midnight) / 「本周」 (Monday 00:00) starts at; None = all."""
    if choice not in ("today", "week"):
        return None
    lt = time.localtime(time.time() if now is None else now)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    return midnight - (lt.tm_wday * 86400 if choice == "week" else 0)


_LIST_KINDS = {"season": "合集", "series": "列表", "fav": "收藏夹", "list": "列表"}


def _key_ident(parts: list[str]) -> str:
    """The id part of a subscription key ``platform:kind:ident[:list kind:list id]`` (B站 lists: 「mid · 合集 1」)."""
    ident = parts[2]
    if len(parts) >= 5:
        ident += f" · {_LIST_KINDS.get(parts[3], parts[3])} {':'.join(parts[4:])}"
    return ident


def src_label(src: str, info: dict | None = None) -> str:
    """The 来自订阅 entry of a subscription key: 「抖音 · 作者（12）」 from ``subscription_sources`` when known, else
    the platform and the id from the key (``platform:kind:ident``)."""
    parts = str(src).split(":")
    if info:
        who = info.get("author") or (_key_ident(parts) if len(parts) >= 3 else str(src))
        return f"{_label_platform(info.get('platform') or '')} · {who}（{info.get('posts', 0)}）"
    return f"{_label_platform(parts[0])} · {_key_ident(parts)}" if len(parts) >= 3 else str(src)


def tag_list(row: dict) -> list[str]:
    """A row's tags (``search`` delivers them joined with ``,``)."""
    t = row.get("tags") or ""
    return [x for x in t.split(",") if x] if isinstance(t, str) else list(t)


def _fmt_tags(row: dict) -> str:
    return ", ".join(tag_list(row))


def _summary(caption: str, n: int = 80) -> str:
    one = " ".join(caption.split())
    return one if len(one) <= n else one[:n - 1] + "…"


def thumb_source(row: dict) -> str:
    """The same visual-only source used by preview requests and their row index."""
    return preview_source(row)


def row_kinds(row: dict) -> tuple[str, ...]:
    values = set(str(row.get("kinds") or "").split(","))
    return tuple(kind for kind in FILE_KINDS if kind in values)


def content_types(row: dict) -> str:
    return "、".join(KIND_LABELS[kind] for kind in row_kinds(row))


def type_badge(row: dict) -> str:
    return " / ".join(KIND_LABELS[kind] for kind in row_kinds(row) if kind not in ("image", "video"))


def placeholder_label(row: dict) -> str:
    """A format label for non-visual files, with no stat, decode or native viewer."""
    if not type_badge(row):
        return ""
    suffix = os.path.splitext(row.get("first_file") or "")[1].lstrip(".").upper()
    return suffix[:8] or type_badge(row)


def has_video(row: dict) -> bool:
    return "video" in row_kinds(row)


class ElidedLabel(QLabel):
    """A one-line label that never widens its window (a long 修改链接 result made the 订阅 window 2400 px wide, a long
    「文件夹改名…」 result this one 1400 px, and they never shrank back): the text is elided to the room it has.
    ``text()`` is the full text; the tooltip shows it when it is cut.  A tooltip the caller set after the text (the
    reasons of failed files) is shown as well - after the full text when that is cut, so it is never out of reach
    (final review regr2 ui-1); ``setText`` forgets it: a caller's tooltip belongs to the text it came with."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        self._full = ""
        self._tip = ""
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setMinimumWidth(0)
        self.setText(text)

    def setText(self, text) -> None:  # noqa: N802
        self._full = str(text or "")
        self._tip = ""
        self._elide()

    def text(self) -> str:
        return self._full

    def setToolTip(self, tip) -> None:  # noqa: N802
        self._tip = str(tip or "")
        self._elide()

    def _elide(self) -> None:
        width = self.contentsRect().width()
        shown = self.fontMetrics().elidedText(self._full, Qt.ElideRight, width) if width > 20 else self._full
        QLabel.setText(self, shown)
        cut = shown != self._full
        if not self._tip:
            tip = self._full if cut else ""
        elif cut and self._full not in self._tip:
            tip = f"{self._full}\n\n{self._tip}"
        else:
            tip = self._tip
        QLabel.setToolTip(self, tip)

    def resizeEvent(self, e) -> None:  # noqa: N802
        super().resizeEvent(e)
        self._elide()
