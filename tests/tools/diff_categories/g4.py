"""G4's allowed change categories for the behaviour-diff gate (v0.16; tests/tools/behaviour_diff.py loads this file).

G4 changes dialogs, settings and the start-up path, which no driver reaches, so it should need none.  The convention
(``register(bd)`` with ``@bd.category(...)``) is in diff_categories/g2.py.
"""
from __future__ import annotations


def register(bd) -> None:
    """No category."""
