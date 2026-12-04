"""v0.14 C0: skip markers for the native pieces of v0.14 that a venv may lack.

* ``requires_libtorrent`` - the libtorrent Python binding (BT);
* ``requires_deno_ejs``  - the deno binary in the interpreter's Scripts folder (the ``deno`` wheel) and the
  yt-dlp-ejs solver scripts (YouTube's JS challenges).

The v0.14 test venv (og\\venv-test) has all three; a venv built from requirements.lock.txt alone has none.  Only
module lookups and a file check: nothing is imported or started here.
"""
from __future__ import annotations

import importlib.util
import sysconfig
from pathlib import Path
from typing import Optional

import pytest


def has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def simulate_libtorrent_available(monkeypatch) -> None:
    """Model availability for pure UI/admission tests without importing native code.

    Native execution keeps requires_libtorrent; missing-component policy has its own
    tests. Only lookup is simulated, so the actual BT gate still runs.
    """
    original = importlib.util.find_spec

    def find_spec(name, *args, **kwargs):
        return object() if name == "libtorrent" else original(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", find_spec)


def deno_exe() -> Optional[Path]:
    """The deno binary the ``deno`` wheel put next to this interpreter, None when there is none."""
    p = Path(sysconfig.get_path("scripts")) / ("deno" + (sysconfig.get_config_var("EXE") or ""))
    return p if p.is_file() else None


requires_libtorrent = pytest.mark.skipif(
    not has_module("libtorrent"),
    reason="libtorrent is not installed in this venv (v0.14 BT tests need the libtorrent 2.0.15 wheel)")

requires_deno_ejs = pytest.mark.skipif(
    deno_exe() is None or not has_module("yt_dlp_ejs"),
    reason="deno (Scripts\\deno.exe of the deno 2.9.8 wheel) or yt-dlp-ejs 0.8.0 is missing in this venv "
           "(v0.14 YouTube solver tests need both)")
