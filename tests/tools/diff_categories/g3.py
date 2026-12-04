"""G3's allowed change categories for the behaviour-diff gate (v0.16; tests/tools/behaviour_diff.py loads this file).

The gate's drivers build their own Scheduler and never run the bulk queue, so G3 should need none.  The convention
(``register(bd)`` with ``@bd.category(...)``) is in diff_categories/g2.py.
"""
from __future__ import annotations


def register(bd) -> None:
    """No category."""
