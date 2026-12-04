"""DB portal section protocol + provider registry (v0.89 Wave B1, research A07).

This is the pure metadata/protocol layer of the DB portal: it stays importable
without any javdb_*/db_* UI dependency so the Studio cold start stays lean
(A07 §3 dependency rule, §10-11). The DbSectionPage contract is duck-typed —
a section page may subclass :class:`DbSectionPage` or implement the same plain
methods/signals on any QWidget subclass (no non-QObject mixin may carry @Slot
under PySide6 6.12, so the optional base class is a full QWidget).

All requests a page makes of its host portal are *signals* (never direct host
mutation), per A07 §4.2.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Any, Callable

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QWidget

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from .db_portal import DbPortalOverlay

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DbSectionProvider:
    """Registration record for one portal section (pure metadata, no widgets).

    ``enabled=False`` renders a reserved navigation slot only: the portal never
    instantiates the page for it (A07 §4.1). ``factory`` receives the portal
    overlay and returns the section page (or None to decline mounting).
    """

    key: str
    title: str = ""
    icon: str = ""
    order: int = 100
    enabled: bool = True
    factory: Callable[["DbPortalOverlay"], "QWidget | None"] | None = None


class DbSectionRegistry:
    """Process-level section table: dedup by key, iterate in (order, key) order."""

    def __init__(self) -> None:
        self._providers: dict[str, DbSectionProvider] = {}

    def register_db_section(self, provider: DbSectionProvider) -> bool:
        key = str(getattr(provider, "key", "") or "").strip()
        if not key:
            logger.warning("db_section: refused provider with empty key: %r", provider)
            return False
        if key in self._providers:
            logger.warning("db_section: duplicate section key %r refused (first provider wins)", key)
            return False
        self._providers[key] = provider
        return True

    def iter_db_sections(self) -> list[DbSectionProvider]:
        return sorted(self._providers.values(), key=lambda p: (p.order, p.key))

    def get_db_section(self, key: str) -> DbSectionProvider | None:
        return self._providers.get(str(key or ""))

    def clear(self) -> None:
        self._providers.clear()

    def __len__(self) -> int:
        return len(self._providers)


_REGISTRY = DbSectionRegistry()


def register_db_section(provider: DbSectionProvider) -> bool:
    """Register a section provider (duplicate keys are refused and logged)."""
    return _REGISTRY.register_db_section(provider)


def iter_db_sections() -> list[DbSectionProvider]:
    """All registered providers sorted by (order, key)."""
    return _REGISTRY.iter_db_sections()


def get_db_section(key: str) -> DbSectionProvider | None:
    """Look one provider up by key (None when unknown)."""
    return _REGISTRY.get_db_section(key)


def reset_db_sections() -> None:
    """Drop every registration (test isolation hook)."""
    _REGISTRY.clear()


class DbSectionPage(QWidget):
    """Optional base class implementing the DbSectionPage protocol.

    Lifecycle state machine driven by the portal (A07 §4.2):

    ``factory creates -> addWidget(stack) -> on_enter(params) ...
    (on_leave/on_enter per switch) -> portal close: on_leave() + shutdown()
    -> deleteLater``.

    ``shutdown`` is idempotent; sections that own workers/sessions override it
    and clear their state the first call. ``has_native_surface`` returns False
    by default: pages that embed native video/web surfaces return True so the
    section router skips snapshot transitions for them.
    """

    exit_requested = Signal()
    switch_requested = Signal(str, dict)
    window_fullscreen_requested = Signal(bool)
    chrome_visibility_requested = Signal(bool)

    section_key: str = ""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._db_section_shut = False

    def on_enter(self, params: dict | None = None) -> None:
        """Called on every activation, including the portal's first open."""

    def on_leave(self) -> None:
        """Called when another section becomes active (portal close uses shutdown)."""

    def shutdown(self) -> None:
        """Deterministic teardown; the portal removes/deletes the page afterwards."""
        if self._db_section_shut:
            return
        self._db_section_shut = True

    def has_native_surface(self) -> bool:
        """True when the page embeds native video/web surfaces (snapshot guard)."""
        return False


# --------------------------------------------------------------------- duck-call helpers

def call_section_enter(page: Any, params: dict | None = None) -> None:
    """Duck-typed ``on_enter(params)``; never raises into the portal."""
    fn = getattr(page, "on_enter", None)
    if not callable(fn):
        return
    try:
        fn(dict(params or {}))
    except Exception:  # noqa: BLE001 - a broken page must not kill the portal
        logger.exception("db_section: on_enter failed for %r", page)


def call_section_leave(page: Any) -> None:
    """Duck-typed ``on_leave()``; never raises into the portal."""
    if page is None:
        return
    fn = getattr(page, "on_leave", None)
    if not callable(fn):
        return
    try:
        fn()
    except Exception:  # noqa: BLE001
        logger.exception("db_section: on_leave failed for %r", page)


def call_section_escape(page: Any) -> bool:
    """Duck-typed optional ``handle_escape()``: True = the page used the key (leave full screen, close a layer)."""
    fn = getattr(page, "handle_escape", None)
    if not callable(fn):
        return False
    try:
        return bool(fn())
    except Exception:  # noqa: BLE001
        logger.exception("db_section: handle_escape failed for %r", page)
        return False


def call_section_shutdown(page: Any) -> None:
    """Duck-typed ``shutdown()``; never raises into the portal."""
    if page is None:
        return
    fn = getattr(page, "shutdown", None)
    if not callable(fn):
        return
    try:
        fn()
    except Exception:  # noqa: BLE001
        logger.exception("db_section: shutdown failed for %r", page)


def section_has_native_surface(page: Any) -> bool:
    """Duck-typed ``has_native_surface()`` (missing/False by default)."""
    fn = getattr(page, "has_native_surface", None)
    if not callable(fn):
        return False
    try:
        return bool(fn())
    except Exception:  # noqa: BLE001
        return False
