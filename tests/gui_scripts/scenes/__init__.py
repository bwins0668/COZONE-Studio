"""Scene builders of tests/gui_scripts/screenshots.py (v0.16 C15), one module per owner so each group edits only its
own file: ``main`` (the main window), ``input`` (v0.17: the link box - pasted links, the preview line, a dropped
file), ``dialogs`` (settings, subscriptions, platform health, library and the viewer, kernel update, login, Cookie
status, maintenance), ``bulk`` (the bulk manager) and ``safety`` (the login / platform safety notices).

Every scene module has ``WINDOWS`` (the ``--only`` names it renders), ``TITLES`` (README titles of its PNGs) and
``shoot(ctx)``; they run in :data:`ORDER` on the main window ``main`` seeded first.  Module level stays free of Qt and
cozone imports (screenshots.py lists the names before it sets up its environment); everything else comes through
``ctx`` (:class:`Context`): ``ctx.sh`` is the screenshots module itself (helpers, seeds, sizes, ``Shots``)."""
from __future__ import annotations

from dataclasses import dataclass, field

ORDER = ("main", "input", "dialogs", "bulk", "safety")


@dataclass
class Context:
    sh: object                      # the screenshots module (pump, show_hidden, seed_*, FULL, WINDOW_TITLES …)
    w: object                       # the seeded main window
    shots: object                   # screenshots.Shots of this theme
    theme: str
    only: set
    states: list = field(default_factory=list)      # the tasks main.prepare seeded


def modules() -> list:
    """The scene modules in :data:`ORDER`."""
    from . import bulk, dialogs, main, safety
    from . import input as input_scene

    by_name = {"main": main, "input": input_scene, "dialogs": dialogs, "bulk": bulk, "safety": safety}
    return [by_name[k] for k in ORDER]


def windows() -> tuple[str, ...]:
    """Every ``--only`` name a scene renders, in scene order."""
    out: list[str] = []
    for m in modules():
        out += [n for n in m.WINDOWS if n not in out]
    return tuple(out)


def titles() -> dict[str, str]:
    out: dict[str, str] = {}
    for m in modules():
        out.update(m.TITLES)
    return out
