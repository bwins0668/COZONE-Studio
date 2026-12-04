"""Audit2 A1 / A2 / A3 crash class: dialogs that own QThreads (已下载内容, 维护, Cookie 状态) are closed via Esc /
× / 关闭 or deleted while a thread still runs, in a *child process* whose exit code must be 0.

Qt's ``QThread: Destroyed while thread '' is still running`` is a fatal abort (0xC0000409): the in-process
GUI tests end with ``os._exit`` (tests/qt_helpers.py) and would never see it, which is how v0.7.0 shipped
with Esc on the thumbnail grid killing the whole application.  The scenarios live in
tests/gui_scripts/dialog_lifetime.py (one process runs them all; ``..`` step lines tell where it died)."""
from __future__ import annotations


def test_dialogs_survive_close_paths_while_threads_run(run_gui_script):
    out = run_gui_script("dialog_lifetime.py", "DIALOG LIFETIME OK", timeout=300)
    assert "Destroyed while thread" not in out
    for name in ("lib_esc_idle_worker", "lib_close_busy_ffmpeg", "maint_esc_busy_worker", "cookie_esc_busy",
                 "exit_with_orphans"):
        assert f"scenario {name} survived" in out, name
