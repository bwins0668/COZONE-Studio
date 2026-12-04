"""COZONE Studio — modern single-window UI package."""
from __future__ import annotations

from .theme import StudioTheme, studio_theme

__all__ = ["StudioWindow", "StudioTheme", "studio_theme"]


def __getattr__(name: str):
    if name == "StudioWindow":
        from .window import StudioWindow

        return StudioWindow
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
