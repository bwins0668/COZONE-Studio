"""Optional per-process validation records and uncaptured timeout stacks."""
from __future__ import annotations

import faulthandler
import json
import os
import re
import time
from pathlib import Path

import pytest

_LIFETIME_FILES = []


def pytest_addoption(parser):
    parser.addoption("--og-evidence-dir", type=Path, default=None,
                     help="write per-worker collection, case/outcome and timeout evidence here")
    parser.addoption("--og-case-timeout", type=float, default=180.0,
                     help="seconds before a stalled test phase dumps its stack and exits unsuccessfully")


def pytest_configure(config):
    directory = config.getoption("og_evidence_dir")
    if directory is not None:
        seconds = config.getoption("og_case_timeout")
        if seconds <= 0:
            raise pytest.UsageError("--og-case-timeout must be positive")
        # A nested serial pytest inherits its parent's worker environment. Only xdist's
        # actual config metadata identifies this process as a worker owning native sinks.
        worker = getattr(config, "workerinput", {}).get("workerid")
        if worker and config.getoption("capture") not in ("sys", "no"):
            raise pytest.UsageError("worker native evidence needs stable handles: use --capture=sys")
        config.pluginmanager.register(Evidence(directory, seconds, worker=worker), "og_case_evidence")


class Evidence:
    def __init__(self, directory: Path, seconds: float, *, worker: str | None = None):
        directory.mkdir(parents=True, exist_ok=True)
        label = re.sub(r"[^A-Za-z0-9_-]", "_", worker or "master")
        base = directory / f"{label}-{os.getpid()}"
        self.events = base.with_suffix(".jsonl").open("a", encoding="utf-8")
        self.trace = base.with_suffix(".trace.log").open("a", encoding="utf-8")
        self.native_path = None
        if worker:
            # execnet sends fd 1 (and Windows fd 2) to NUL after saving its protocol pipe.
            # Keep native output in one stable file for this worker's whole lifetime.
            self.native_path = base.with_suffix(".native.log")
            native = self.native_path.open("ab", buffering=0)
            _LIFETIME_FILES.append(native)
            for fd in (1, 2):
                os.dup2(native.fileno(), fd)
            if os.name == "nt":
                import ctypes
                import msvcrt

                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel.SetStdHandle.argtypes = [ctypes.c_ulong, ctypes.c_void_p]
                kernel.SetStdHandle.restype = ctypes.c_int
                for standard, fd in ((-11, 1), (-12, 2)):
                    if not kernel.SetStdHandle(ctypes.c_ulong(standard).value, msvcrt.get_osfhandle(fd)):
                        raise ctypes.WinError(ctypes.get_last_error())
        self.seconds = seconds
        self.record("configure", pid=os.getpid(), worker=label,
                    native_log=str(self.native_path) if self.native_path else None)

    def record(self, event, **data):
        self.events.write(json.dumps({"at": time.time(), "event": event, **data}, ensure_ascii=False) + "\n")
        self.events.flush()

    def arm(self, seconds=None):
        # A real file survives pytest/xdist capture and remains readable after a stuck worker exits.
        faulthandler.dump_traceback_later(seconds or self.seconds, file=self.trace, exit=True)

    def pytest_collection_finish(self, session):
        self.record("collection", nodeids=[item.nodeid for item in session.items])

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(self, item):
        self.record("setup", nodeid=item.nodeid)
        self.arm()

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_call(self, item):
        self.record("call", nodeid=item.nodeid)
        self.arm()

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_teardown(self, item):
        self.record("teardown", nodeid=item.nodeid)
        self.arm()

    def pytest_runtest_logreport(self, report):
        data = {"nodeid": report.nodeid, "when": report.when, "outcome": report.outcome,
                "duration": report.duration}
        if report.failed:
            data["failure"] = str(report.longrepr)
        self.record("report", **data)
        if report.when == "teardown":
            faulthandler.cancel_dump_traceback_later()

    def pytest_sessionfinish(self, session, exitstatus):
        self.record("session_finish", exitstatus=int(exitstatus))

    @pytest.hookimpl(tryfirst=True)
    def pytest_unconfigure(self, config):
        self.record("unconfigure")
        # Keep both files open through Qt/Python teardown, which can itself be the stalled phase.
        self.arm(max(30.0, self.seconds))
