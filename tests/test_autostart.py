"""core.autostart against a fake ``winreg`` -- the real HKCU Run key is never written.

All Run values are synthetic. The session registry write guard separately proves that
accidental real mutations are intercepted; no real user Run value is read.

v0.11: ``refresh_command`` (the packaged build re-points a Run value that starts another COZONE.exe) and the
conftest registry write guard's self-test.
"""
from __future__ import annotations

import logging
import sys

import pytest

from cozone.core import autostart
from cozone.core.legacy_names import LEGACY_RUN_VALUE


class _Key:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeWinreg:
    HKEY_CURRENT_USER = "HKCU"
    KEY_READ = 0x20019
    KEY_SET_VALUE = 0x0002
    REG_SZ = 1

    def __init__(self, fail: bool = False):
        self.values: dict[str, str] = {}
        self.fail = fail
        self.opened: list[tuple] = []

    def _open(self, hive, path, reserved=0, access=0):
        self.opened.append((hive, path, access))
        if self.fail:
            raise OSError(5, "access denied")
        return _Key()

    OpenKey = _open
    CreateKeyEx = _open

    def QueryValueEx(self, key, name):
        if name in self.values:
            return self.values[name], self.REG_SZ
        raise FileNotFoundError(2, "value not found")

    def SetValueEx(self, key, name, reserved, kind, value):
        assert kind == self.REG_SZ
        self.values[name] = value

    def DeleteValue(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(2, "value not found")
        del self.values[name]


@pytest.fixture
def fake(monkeypatch):
    f = FakeWinreg()
    monkeypatch.setattr(autostart, "winreg", f)
    yield f


def test_command_source_and_frozen(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert autostart.command() == f'"{sys.executable}" -m cozone --tray'
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\Apps\COZONE\COZONE.exe")
    assert autostart.command() == r'"C:\Apps\COZONE\COZONE.exe" --tray'
    assert autostart.TRAY_FLAG == "--tray"


def test_enable_disable_roundtrip(fake, monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert autostart.is_enabled() is False and autostart.current_command() == ""
    assert autostart.set_enabled(True) is True
    assert fake.values == {"COZONE": autostart.command()}
    assert autostart.is_enabled() is True and autostart.current_command() == autostart.command()
    assert all(path == autostart.RUN_KEY and hive == "HKCU" for hive, path, _ in fake.opened)
    # re-enabling refreshes the command (e.g. after the exe moved)
    monkeypatch.setattr(sys, "executable", r"D:\new\python.exe")
    assert autostart.set_enabled(True) is True
    assert fake.values["COZONE"] == r'"D:\new\python.exe" -m cozone --tray'
    assert autostart.set_enabled(False) is True
    assert fake.values == {} and autostart.is_enabled() is False
    assert autostart.set_enabled(False) is True, "disabling twice is fine"


def test_registry_errors_are_tolerated(monkeypatch):
    monkeypatch.setattr(autostart, "winreg", FakeWinreg(fail=True))
    assert autostart.is_enabled() is False
    assert autostart.current_command() == ""
    assert autostart.set_enabled(True) is False
    assert autostart.set_enabled(False) is False
    monkeypatch.setattr(autostart, "winreg", None)
    assert autostart.is_enabled() is False and autostart.set_enabled(True) is False


# ====================================================================== v0.11: Run value follows the new exe
OLD = r"C:\Apps\Previous-0.10\COZONE.exe"
NEW = r"D:\Tools\Current-0.11\COZONE.exe"


def test_exe_of_parses_run_command_lines():
    assert autostart.exe_of(r'"C:\a b\COZONE.exe" --tray') == r"C:\a b\COZONE.exe"
    assert autostart.exe_of(r"C:\x\COZONE.exe --tray") == r"C:\x\COZONE.exe"
    assert autostart.exe_of(r'"C:\unterminated') == r"C:\unterminated"
    assert autostart.exe_of("") == "" and autostart.exe_of("   ") == ""


def test_refresh_command_points_a_moved_run_value_at_this_exe(fake, monkeypatch, caplog):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", NEW)
    fake.values["COZONE"] = f'"{OLD}" --tray'
    with caplog.at_level(logging.INFO, logger="cozone.autostart"):
        assert autostart.refresh_command(True) is True
    assert fake.values == {"COZONE": f'"{NEW}" --tray'}
    assert any("已改为当前版本" in r.getMessage() and OLD in r.getMessage() for r in caplog.records)
    # already this exe (any spelling of the same path): nothing is written; only the value
    # itself and the legacy name are read (v0.91 checks both value names)
    fake.values["COZONE"] = f'"{NEW.lower()}" --tray'
    opened = len(fake.opened)
    assert autostart.refresh_command(True) is False
    assert fake.values["COZONE"] == f'"{NEW.lower()}" --tray' and len(fake.opened) == opened + 2, "reads the value and the legacy name only"
    # a legacy value that already names this exe migrates to the new value name and the
    # owned legacy value is removed (v0.91)
    fake.values.clear()
    fake.values[LEGACY_RUN_VALUE] = f'"{NEW.lower()}" --tray'
    assert autostart.refresh_command(True) is True
    assert fake.values == {"COZONE": f'"{NEW}" --tray'}
    # 开机自启 off in the settings: a stray value is left alone
    fake.values["COZONE"] = f'"{OLD}" --tray'
    assert autostart.refresh_command(False) is False and fake.values["COZONE"] == f'"{OLD}" --tray'
    # no Run value (the user / Windows removed it): it stays removed
    fake.values.clear()
    assert autostart.refresh_command(True) is False and fake.values == {}


def test_refresh_command_never_touches_the_registry_from_source(fake, monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    fake.values[LEGACY_RUN_VALUE] = f'"{OLD}" --tray'
    assert autostart.refresh_command(True) is False
    assert fake.opened == [] and fake.values[LEGACY_RUN_VALUE] == f'"{OLD}" --tray', "source runs do not even read"


def test_refresh_command_tolerates_registry_errors(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", NEW)
    broken = FakeWinreg(fail=True)
    monkeypatch.setattr(autostart, "winreg", broken)
    assert autostart.refresh_command(True) is False

    class WriteFails(FakeWinreg):
        def SetValueEx(self, *a):
            raise PermissionError(5, "access denied")

    wf = WriteFails()
    wf.values[LEGACY_RUN_VALUE] = f'"{OLD}" --tray'
    monkeypatch.setattr(autostart, "winreg", wf)
    assert autostart.refresh_command(True) is False and wf.values[LEGACY_RUN_VALUE] == f'"{OLD}" --tray'
    monkeypatch.setattr(autostart, "winreg", None)
    assert autostart.refresh_command(True) is False


# ====================================================================== conftest registry guard (self-test)
def test_registry_guard_blocks_real_writes(registry_guard, monkeypatch):
    import winreg

    assert registry_guard.active
    assert winreg.SetValueEx.__module__ != "winreg", "the write functions are replaced for every test"
    with pytest.raises(registry_guard.Blocked):
        winreg.SetValueEx(None, "COZONEGuardTest", 0, winreg.REG_SZ, "x")
    with pytest.raises(registry_guard.Blocked):
        winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, r"Software\COZONEGuardTest", 0, winreg.KEY_SET_VALUE)
    with pytest.raises(registry_guard.Blocked):
        winreg.DeleteValue(None, "COZONEGuardTest")
    # product code that swallows registry errors is caught too: the guard records the attempt
    monkeypatch.setattr(autostart, "winreg", winreg)
    assert autostart.set_enabled(True) is False
    assert len(registry_guard.attempts) == 4 and "CreateKeyEx" in registry_guard.attempts[-1]
    # Exercise reads with a synthetic registry too; never inspect the user's startup setting.
    monkeypatch.setattr(autostart, "winreg", FakeWinreg())
    assert isinstance(autostart.current_command(), str)
    registry_guard.attempts.clear()            # provoked on purpose: the teardown check must not fail this test


@pytest.mark.allow_registry_write
def test_registry_guard_can_be_lifted_explicitly(registry_guard):
    import winreg

    assert not registry_guard.active
    assert winreg.SetValueEx.__module__ == "winreg", "an opted-in test sees the real functions (none is called here)"
