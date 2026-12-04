"""``python -m cozone --help`` prints the usage and ``--version`` prints the product version, each without
starting the GUI or writing the real %APPDATA% (v0.9: a help request used to open the GUI there)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from cozone import __version__

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("arg", ["--help", "-h"])
def test_help_prints_usage_without_starting_the_gui(arg, tmp_path):
    env = dict(os.environ, APPDATA=str(tmp_path), PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8")
    p = subprocess.run([sys.executable, "-X", "utf8", "-m", "cozone", arg], env=env, cwd=str(ROOT),
                       capture_output=True, timeout=60)
    out = p.stdout.decode("utf-8", "replace")
    assert p.returncode == 0, out + p.stderr.decode("utf-8", "replace")
    assert "--cli" in out and "--tray" in out
    assert not (tmp_path / "COZONE").exists()          # nothing was created in the (redirected) app data


def test_version_prints_the_version_without_starting_the_gui(tmp_path):
    # No Qt import or init, no settings/update bootstrap and no user directory: one line, exit 0.
    env = dict(os.environ, APPDATA=str(tmp_path), PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8")
    p = subprocess.run([sys.executable, "-X", "utf8", "-m", "cozone", "--version"], env=env, cwd=str(ROOT),
                       capture_output=True, timeout=60)
    out = p.stdout.decode("utf-8", "replace")
    assert p.returncode == 0, out + p.stderr.decode("utf-8", "replace")
    assert out.strip() == f"COZONE {__version__}"
    assert not (tmp_path / "COZONE").exists()
