"""v0.56: Studio is the sole desktop shell; legacy --ui-v3 / --ui-legacy flags route to Studio cleanly."""
from __future__ import annotations

import os
import sys


def test_cli_ui_flags_set_env(monkeypatch):
    import cozone.__main__ as m
    import cozone.gui.app as app

    captured = {}

    def fake_run_gui(start_in_tray=False):
        captured["studio"] = os.environ.get("OG_UI_STUDIO")
        captured["tray"] = start_in_tray
        return 0

    monkeypatch.setattr(app, "run_gui", fake_run_gui)

    for flag in ("--ui-v3", "--ui-legacy", "--ui-studio"):
        monkeypatch.delenv("OG_UI_STUDIO", raising=False)
        monkeypatch.setattr(sys, "argv", ["cozone", flag])
        assert m.main() == 0
        assert captured["studio"] == "1"

    monkeypatch.delenv("OG_UI_STUDIO", raising=False)
    monkeypatch.setattr(sys, "argv", ["cozone", "--tray"])
    assert m.main() == 0
    assert captured["studio"] == "1" and captured["tray"] is True