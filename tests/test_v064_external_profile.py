"""Exercise external testing through the real application entry point."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

from cozone.core import autostart


def test_real_app_start_and_quit_keep_normal_profile_untouched(og_tmp, child_env):
    normal = og_tmp / "normal-appdata" / "COZONE"
    normal.mkdir(parents=True)
    settings = normal / "settings.json"
    settings.write_bytes(b'{"autostart":true,"out_dir":"normal-sentinel"}')
    local = og_tmp / "normal-local-appdata"
    local.mkdir()
    env = child_env(normal.parent, LOCALAPPDATA=str(local))
    command = [sys.executable, "-m", "cozone"]
    diagnostic = og_tmp / "external-studio.log"
    with diagnostic.open("wb") as output, subprocess.Popen(
        [*command, "--test-profile"], env=env, stdout=output, stderr=subprocess.STDOUT,
    ) as studio:
        try:
            deadline = time.monotonic() + 30
            database = None
            while studio.poll() is None and time.monotonic() < deadline:
                database = next((local / "COZONE-Test").glob("*/AppData/COZONE/bulk_queue.sqlite3"), None)
                if database:
                    break
                time.sleep(0.1)
            assert database is not None, diagnostic.read_text("utf-8", errors="replace")
            profile = database.parents[2]
            assert (profile / "Home" / "Downloads" / "COZONE").is_dir()
            assert not (database.parent / "browser_bridge.json").exists()

            normal_quit = subprocess.run([*command, "--quit"], env=env, timeout=15, capture_output=True)
            assert normal_quit.returncode == 1, normal_quit.stderr
            assert studio.poll() is None, "normal quit reached the external test instance"
            test_quit = subprocess.run([*command, "--test-profile", "--quit"], env=env, timeout=15,
                                       capture_output=True)
            assert test_quit.returncode == 0, test_quit.stderr
            assert studio.wait(timeout=15) == 0
        finally:
            if studio.poll() is None:
                studio.kill()
    assert list(normal.iterdir()) == [settings]
    assert settings.read_bytes() == b'{"autostart":true,"out_dir":"normal-sentinel"}'


def test_external_profile_blocks_every_autostart_registry_access(monkeypatch):
    attempts = []

    def registry_access(*args):
        attempts.append(args)
        raise OSError("fake registry unavailable")

    registry = SimpleNamespace(OpenKey=registry_access, CreateKeyEx=registry_access, HKEY_CURRENT_USER=1,
                               KEY_READ=1, KEY_SET_VALUE=2)
    monkeypatch.setattr(autostart, "winreg", registry)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("OG_EXTERNAL_TEST_PROFILE", "1")
    assert autostart.current_command() == ""
    assert autostart.set_enabled(True) is False
    assert autostart.set_enabled(False) is False
    assert autostart.refresh_command(True) is False
    assert attempts == []


def test_invalid_test_profile_command_stops_before_touching_settings(og_tmp, child_env):
    local = og_tmp / "normal-local-appdata"
    result = subprocess.run([sys.executable, "-m", "cozone", "--test-profile", "--worker"],
                            env=child_env(og_tmp / "appdata", LOCALAPPDATA=str(local)), timeout=15,
                            capture_output=True)
    assert result.returncode == 2
    assert b"--test-profile [--quit]" in result.stderr
    assert not local.exists()


def test_packaged_copy_identity_is_versioned_and_location_scoped(og_tmp, monkeypatch):
    from cozone.core import external_test_profile as profile

    local = og_tmp / "local"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("APPDATA", str(og_tmp / "normal-appdata"))
    monkeypatch.setenv("USERPROFILE", str(og_tmp / "normal-home"))
    # Keep tempfile's process-wide cache and environment restoration local to each simulated launch.
    paths = []
    for bundle in ("bundle A", "bundle B"):
        with monkeypatch.context() as scoped:
            scoped.setattr(sys, "executable", str(og_tmp / bundle / "COZONE.exe"))
            scoped.setattr(profile.tempfile, "tempdir", None)
            scoped.setenv("LOCALAPPDATA", str(local))
            for key in ("APPDATA", "USERPROFILE", "HOME", "TEMP", "TMP", "TMPDIR",
                        "OG_EXTERNAL_TEST_PROFILE", "OG_DISABLE_BRIDGE"):
                scoped.setenv(key, os.environ.get(key, ""))
            profile.activate_external_test_profile()
            appdata = Path(os.environ["APPDATA"])
            assert appdata.parent.parent == local / "COZONE-Test"
            assert appdata.parent.name.startswith(f"v{profile.__version__}-")
            assert os.environ["OG_DISABLE_BRIDGE"] == "1"
            profile.activate_external_test_profile()
            assert Path(os.environ["APPDATA"]) == appdata
            paths.append(appdata)
    assert paths[0] != paths[1]
