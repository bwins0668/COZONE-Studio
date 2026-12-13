"""Keep external test runs separate from the user's normal COZONE profile."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sys
import tempfile

from .. import __version__

_FLAG = "OG_EXTERNAL_TEST_PROFILE"


def external_test_active() -> bool:
    return os.environ.get(_FLAG) == "1"


def activate_external_test_profile() -> None:
    """Run before updater, settings, Qt or worker setup, even for isolated quit."""
    if external_test_active():
        return
    location = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) \
        else Path(__file__).resolve().parents[2]
    bundle_id = hashlib.sha256(os.fsencode(os.path.normcase(str(location)))).hexdigest()[:12]
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local").resolve()
    root = local / "COZONE-Test" / f"v{__version__}-{bundle_id}"
    home = root / "Home"
    tmp = root / "Temp"
    paths = {"APPDATA": root / "AppData", "LOCALAPPDATA": root / "LocalAppData",
             "USERPROFILE": home, "HOME": home, "TEMP": tmp, "TMP": tmp, "TMPDIR": tmp}
    # Do not follow an existing junction out of the isolated directory tree.
    for directory in (root, *dict.fromkeys(paths.values()), home / "Downloads" / "COZONE"):
        if directory.resolve() != directory:
            raise OSError(f"External test directory redirects elsewhere: {directory}")
        directory.mkdir(parents=True, exist_ok=True)
    # The updater and the desktop shortcut still need the user's real folders.
    for name in ("USERPROFILE", "LOCALAPPDATA"):
        original = os.environ.get(name)
        if original and not os.environ.get(f"OG_REAL_{name}"):
            os.environ[f"OG_REAL_{name}"] = original
    os.environ.update({name: str(path) for name, path in paths.items()})
    os.environ.update({_FLAG: "1", "OG_DISABLE_BRIDGE": "1"})
    tempfile.tempdir = None
