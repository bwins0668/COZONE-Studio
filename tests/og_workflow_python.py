"""Portable interpreter selection for the real-child workflow suites (v0.26 ... v0.29).

Those suites start a child with the interpreter that runs pytest and used to hardcode one
machine's venv (.../Temp/og/venv-test/Scripts/python.exe), so they failed on every other
machine or venv.  workflow_python() is the interpreter such a child is started with: OG_TEST_PYTHON
when it is set, otherwise the interpreter running pytest.  require_workflow_python() only proves that
interpreter can import what the children import and skips the test with a clear reason when it
cannot (a build-only venv without PySide6, the libtorrent binding, ...).  The probe runs
python -I -c "import ...", exactly the way the children are started; nothing of the application
is imported or started here.

This module is imported by the test modules themselves (also when they run as a standalone child),
so it must stay standard library + pytest only.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Iterable, Sequence

import pytest

ENV_VAR = "OG_TEST_PYTHON"
_PROBES: dict[tuple[str, tuple[str, ...]], str | None] = {}


def workflow_python() -> Path:
    """The interpreter the workflow suites start their children with (no probing, no child process)."""
    chosen = os.environ.get(ENV_VAR, "").strip()
    return Path(chosen) if chosen else Path(sys.executable)


def _probe(python: Path, modules: Sequence[str]) -> str | None:
    """None when python -I can import modules, else a one-line reason (cached per interpreter)."""
    key = (str(python), tuple(modules))
    if key not in _PROBES:
        code = "import " + ", ".join(modules) if modules else "pass"
        try:
            done = subprocess.run([str(python), "-I", "-B", "-X", "utf8", "-c", code],
                                  capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.SubprocessError) as error:
            _PROBES[key] = f"{type(error).__name__}: {error}"
        else:
            if done.returncode == 0:
                _PROBES[key] = None
            else:
                tail = (done.stderr or done.stdout).strip().splitlines()
                _PROBES[key] = tail[-1] if tail else f"exit code {done.returncode}"
    return _PROBES[key]


def require_workflow_python(modules: Iterable[str] = (), *, suite: str = "this real-workflow suite") -> Path:
    """The validated interpreter for suite, or pytest.skip naming every candidate tried."""
    wanted = tuple(modules)
    needed = ", ".join(wanted) if wanted else "the test dependencies"
    candidates: list[tuple[Path, str]] = []
    override = os.environ.get(ENV_VAR, "").strip()
    if override:
        candidates.append((Path(override), ENV_VAR))
    candidates.append((Path(sys.executable), "sys.executable"))
    problems = []
    for python, source in candidates:
        if not python.is_file():
            problems.append(f"{source} ({python}) does not exist")
            continue
        problem = _probe(python, wanted)
        if problem is None:
            return python
        problems.append(f"{source} ({python}) cannot import {needed}: {problem}")
    pytest.skip(f"{suite} needs a Python that can import {needed}. " + "; ".join(problems)
                + f". Set {ENV_VAR} to such an interpreter.")
