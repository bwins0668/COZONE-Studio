"""v0.17 G1: what goes wrong is written down.

* Qt's own warnings go into app.log (``gui.app.install_qt_message_log`` -> ``logsetup.qt_message_handler``), the same
  text at most once a minute, and Qt's output before still goes on; a fatal one is written to crash.log first;
* an exception Python could not raise (``__del__``) goes into app.log (``sys.unraisablehook``);
* a download process (``--worker``) turns faulthandler on on its stderr: a traceback it dumps arrives in the
  scheduler's event stream as log lines - the task's log.

The real hooks run in child processes (a temp %APPDATA%); the rate rule with a fake clock in process.
"""
from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

from cozone.core import logsetup
from cozone.core.events import parse_line

ROOT = Path(__file__).resolve().parents[1]


def _run(code: str, og_tmp, child_env, **kw) -> subprocess.CompletedProcess:
    env = child_env(og_tmp / "appdata")
    env["PYTHONPATH"] = str(ROOT)
    return subprocess.run([sys.executable, "-X", "utf8", "-c", code], env=env, cwd=str(og_tmp), capture_output=True,
                          timeout=120, **kw)


class _Mode:
    def __init__(self, name):
        self.name = name


class _Records(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines: list = []

    def emit(self, record):
        self.lines.append((record.levelno, record.getMessage()))


def test_the_handler_writes_a_message_once_a_minute_and_forwards_every_one(og_tmp):
    log = logging.getLogger("og-test-qt")
    log.propagate = False
    rec = _Records()
    log.addHandler(rec)
    now = [100.0]
    forwarded: list = []
    crash = og_tmp / "crash.log"
    h = logsetup.qt_message_handler(log, clock=lambda: now[0], crash_file=lambda: crash,
                                    forward=lambda m, c, t: forwarded.append(t))
    try:
        warn = _Mode("QtWarningMsg")
        h(warn, None, "QWidget::repaint: Recursive repaint detected")
        h(warn, None, "QWidget::repaint: Recursive repaint detected")
        h(_Mode("QtCriticalMsg"), None, "another one")
        h(_Mode("QtDebugMsg"), None, "debug is never written")
        h(_Mode("QtInfoMsg"), None, "info is never written")
        now[0] += logsetup.QT_REPEAT_S - 1
        h(warn, None, "QWidget::repaint: Recursive repaint detected")
        assert rec.lines == [(logging.WARNING, "Qt：QWidget::repaint: Recursive repaint detected"),
                             (logging.ERROR, "Qt：another one")]
        now[0] += 1
        h(warn, None, "QWidget::repaint: Recursive repaint detected")
        assert len(rec.lines) == 3 and not crash.exists()
        assert len(forwarded) == 7                                   # (Qt's output before goes on, every time)
        h(_Mode("QtFatalMsg"), None, "the end")
        assert "Qt 致命错误：the end" in crash.read_text("utf-8") and rec.lines[-1] == (logging.CRITICAL, "Qt：the end")
    finally:
        log.removeHandler(rec)


def test_a_broken_forward_or_log_never_raises(og_tmp):
    def boom(*a):
        raise RuntimeError("x")

    log = logging.getLogger("og-test-qt-broken")
    log.propagate = False
    h = logsetup.qt_message_handler(log, forward=boom, crash_file=boom)
    h(_Mode("QtFatalMsg"), None, "still fine")
    h(object(), None, "no mode name")


QT_CHILD = r"""
import sys, logging
from PySide6.QtCore import qWarning
from PySide6.QtWidgets import QApplication
app = QApplication(sys.argv)
from cozone.core.logsetup import setup_logging
from cozone.gui import app as A
path = setup_logging()
A.install_exception_hooks()
A.install_qt_message_log()
assert A.install_qt_message_log() is A.install_qt_message_log()    # (installed once)
qWarning("og-test-warning-1")
qWarning("og-test-warning-1")
qWarning("og-test-warning-2")

class Broken:
    def __del__(self):
        1 / 0

b = Broken()
del b
for h in logging.getLogger("cozone").handlers:
    h.flush()
A.remove_exception_hooks()
qWarning("og-test-after-removal")
print("@@" + str(path))
"""


def test_qt_warnings_and_unraisable_exceptions_reach_app_log(og_tmp, child_env):
    r = _run(QT_CHILD, og_tmp, child_env, text=True, encoding="utf-8")
    line = next((ln for ln in r.stdout.splitlines() if ln.startswith("@@")), None)
    assert r.returncode == 0 and line, (r.returncode, r.stdout[-2000:], r.stderr[-3000:])
    log = Path(line[2:]).read_text("utf-8")
    assert log.count("og-test-warning-1") == 1 and log.count("og-test-warning-2") == 1, log
    assert "WARNING cozone.qt: Qt：og-test-warning-1" in log
    assert "无法抛出的异常" in log and "ZeroDivisionError" in log and "Broken.__del__" in log, log
    assert "og-test-after-removal" not in log
    # Qt's output goes on as before (stderr), the repeat too
    assert r.stderr.count("og-test-warning-1") == 2 and "og-test-after-removal" in r.stderr, r.stderr[-2000:]
    assert (og_tmp / "appdata" / "COZONE" / "logs" / "crash.log").is_file()


WORKER_CHILD = r"""
import json, sys, faulthandler
sys.argv = ["cozone", "--worker"]
from cozone.core import worker, worker_proc
from cozone.core.models import TaskSpec
spec = TaskSpec(url="https://x.com/nasa/status/1", platform="x", kind="single", out_dir=sys.argv[0])
worker_proc.read_spec = lambda: json.dumps(spec.to_dict())
def fake_run(spec, em=None):
    sys.stdout.flush()
    faulthandler.dump_traceback()          # (what a native crash would print: to the stderr faulthandler has)
    print("@@enabled " + str(faulthandler.is_enabled()), flush=True)
worker.run_worker = fake_run
from cozone import __main__ as M
sys.exit(M.main())
"""


def test_a_worker_prints_its_native_traceback_into_the_event_stream(og_tmp, child_env):
    env = child_env(og_tmp / "appdata")
    env["PYTHONPATH"] = str(ROOT)
    # as the scheduler starts a worker: stdout a pipe, stderr merged into it (scheduler._spawn)
    proc = subprocess.run([sys.executable, "-X", "utf8", "-c", WORKER_CHILD], env=env, cwd=str(og_tmp),
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
    lines = proc.stdout.decode("utf-8", "replace").splitlines()
    events = [parse_line(ln) for ln in lines]
    logs = [e["msg"] for e in events if e.get("t") == "log"]
    assert proc.returncode == 0, lines[-40:]
    assert "@@enabled True" in logs, lines[-40:]
    assert any(m.startswith(("Current thread", "Thread 0x")) for m in logs), lines[-40:]
    assert any('File "<string>"' in m and "fake_run" in m for m in logs), lines[-40:]


def test_the_worker_start_up_turns_faulthandler_on(monkeypatch):
    import io

    import faulthandler

    calls: list = []
    monkeypatch.setattr(faulthandler, "enable", lambda **kw: calls.append(kw))
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    assert logsetup.enable_worker_faulthandler() is True and calls and calls[0]["all_threads"] is True
    monkeypatch.setattr(sys, "stderr", None)
    assert logsetup.enable_worker_faulthandler() is False
