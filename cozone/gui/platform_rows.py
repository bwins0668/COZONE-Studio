"""「我使用的平台」 in the platform tables (v0.16, G4).

设置's four platform tables, 登录管理, Cookie 状态 and 平台状态 hide the rows of the platforms the user does not use
(``setRowHidden``: every row stays, so saving and the tests still go by platform key / row index).  One
:class:`ShowAllButton` in the window's bottom row - 「显示全部平台（N）」 / 「只显示我使用的平台」 - shows them
again; it takes no height from the tables (they show as many rows as before).

What is shown comes from the main window (``MainWindow._platform_scope``, mw_safety): the platforms in use, plus the
ones that are never hidden (with tasks, a login problem, paused / cooling down / resting).  A window opened without the
main window shows every platform.
"""
from __future__ import annotations

from PySide6.QtWidgets import QPushButton

from ..core import platforms as PF

SHOW_ALL = "显示全部平台（{n}）"
SHOW_MINE = "只显示我使用的平台"
SHOW_ALL_TIP = ("这里只列出「我使用的平台」（设置 → 常规）；其余平台照常保存，它们的链接照样能下载。"
                "有任务、登录有问题、暂停或冷却中的平台始终显示")


def _link_qss(theme_name: str) -> str:
    """The toggle reads as a link (accent text on the flat button): plain text looked like a status label."""
    from .theme import token_hex

    return f"QPushButton#showAllPlatforms {{ color: {token_hex('accent_text', theme_name)}; }}"


def window_hook(widget, name: str):
    """The callable ``name`` of ``widget`` or of one of its ancestors (the main window), None when none has it."""
    w = widget
    while w is not None:
        fn = getattr(w, name, None)
        if callable(fn):
            return fn
        w = w.parent() if hasattr(w, "parent") else None
    return None


def scope_of(widget, choice=None) -> tuple[str, ...]:
    """The platforms the lists of ``widget``'s window show (registry order): the main window's 「我使用的平台」
    (``choice``: a value being edited in 设置, 'auto' or a list), every platform without a main window."""
    fn = window_hook(widget, "_platform_scope")
    if fn is not None:
        try:
            got = fn(choice) if choice is not None else fn()
            return tuple(got[0])
        except Exception:  # noqa: BLE001 - a display filter: show everything instead
            pass
    if isinstance(choice, (list, tuple)):
        return PF.visible({"my_platforms": choice}, ())
    return tuple(p.key for p in PF.REGISTRY)


class ShowAllButton(QPushButton):
    """The 「显示全部平台（N）」 toggle of one window and the tables it filters (``add_table(table, platforms)``:
    the platform of each row, in row order).  Invisible while nothing is hidden."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._tables: list = []                  # (table, [platform of each row])
        self.visible_platforms: frozenset = frozenset(p.key for p in PF.REGISTRY)
        self.show_all = False
        self._context = True                     # the window shows a filtered table right now (设置: its page)
        self.setToolTip(SHOW_ALL_TIP)
        self.setObjectName("showAllPlatforms")
        try:
            from .theme import set_tier

            set_tier(self, "quiet")
        except Exception:  # noqa: BLE001 - the plain look then
            pass
        self.clicked.connect(self.toggle)
        self.setVisible(False)

    def add_table(self, table, platforms) -> None:
        self._tables.append((table, list(platforms)))
        self.apply()

    def set_visible_platforms(self, platforms) -> None:
        """The platforms in use now (the rest is hidden unless 「显示全部平台」 is on)."""
        self.visible_platforms = frozenset(platforms)
        self.apply()

    def set_context(self, on: bool) -> None:
        """Whether the button belongs on screen at all now (设置: only on a page with a platform table)."""
        self._context = bool(on)
        self.apply()

    def hidden_platforms(self) -> list[str]:
        """The platforms of the tables that are not in use (shown only with 「显示全部平台」), registry order."""
        rows = {p for _t, ps in self._tables for p in ps}
        return [p for p in PF.ordered(rows) if p not in self.visible_platforms]

    def row_hidden(self, platform: str) -> bool:
        return not self.show_all and platform not in self.visible_platforms

    def apply(self) -> None:
        for table, plats in self._tables:
            for row, p in enumerate(plats):
                if row < table.rowCount():
                    table.setRowHidden(row, self.row_hidden(p))
        n = len(self.hidden_platforms())
        self.setText(SHOW_MINE if self.show_all else SHOW_ALL.format(n=n))
        self.setVisible(bool(n) and self._context)

    def toggle(self) -> None:
        self.show_all = not self.show_all
        self.apply()


try:
    from . import theme as _theme

    _theme.register_qss("platform_rows", _link_qss)
except Exception:  # noqa: BLE001 - the plain flat look then
    pass
