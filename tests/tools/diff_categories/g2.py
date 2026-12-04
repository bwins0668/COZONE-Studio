"""G2's allowed change categories for the behaviour-diff gate (v0.16; tests/tools/behaviour_diff.py loads this file).

Declare a category inside ``register`` and enable it per run with ``--allow name`` (or ``OG_DIFF_ALLOW``)::

    def register(bd) -> None:
        @bd.category("v016-ig-field-cut", "marker", "what differs, for which inputs, and why")
        def _ig_field_cut(old: dict, new: dict) -> bool:
            cfg = (old["case"].get("cfg") or {}).get("f") or {}
            return cfg.get("style") == "ig" and ... and not new["rec"].get("violation")

``bd`` is the gate module: ``bd.category``, ``bd.changed_fields``, ``bd.first_divergence``, ``bd.finish_text``,
``bd.where``.  A predicate gets ``{"case", "rec"}`` of the old and the new tree (the gate's docstring has the record
shapes) and returns True only when the declared change explains the whole difference.  Keep it narrow.
"""
from __future__ import annotations


def register(bd) -> None:
    """G2 (v0.16): ``v016-ig-field-cut``."""

    @bd.category("v016-ig-field-cut", "marker",
                 "G2 v0.16 P1: an Instagram profile whose wall is the server's field_exception refusal (the model's "
                 "Config.wall_kind 'field'; drawn only with OG_MODEL_WALLS=1): the cut now reports its depth like the "
                 "429 wall (two rounds without progress, then a forced full scan every 7 days only), so logs, forced "
                 "scans, looked-at posts and markers differ - 6c76890 forces a full scan on every run and breaks TAIL "
                 "there.  The new tree breaks nothing.")
    def _ig_field_cut(old: dict, new: dict) -> bool:
        cfg = (old["case"].get("cfg") or {}).get("f") or {}
        return (cfg.get("style") == "ig" and cfg.get("wall") is not None and cfg.get("wall_kind") == "field"
                and not new["rec"].get("violation"))
