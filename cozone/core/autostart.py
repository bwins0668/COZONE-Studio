"""Start COZONE at login (hidden in the system tray).

On Windows, implemented through the per-user Run key
``HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run`` (value ``COZONE``).
On macOS (``darwin``), implemented through a per-user LaunchAgent plist
``~/Library/LaunchAgents/com.cozone.app.plist`` written via stdlib ``plistlib``.
No administrator / root rights are needed on either platform.

The command is ``"<COZONE.exe>" --tray`` (or ``[sys.executable, "--tray"]``) for the frozen
build and ``"<python>" -m cozone --tray`` when running from source.

Every function tolerates registry / filesystem errors (and a missing ``winreg`` on non-Windows
platforms): ``is_enabled()`` then answers False and ``set_enabled()`` returns False.

v0.11 / v1.0.0: :func:`refresh_command` (called once at start-up by the packaged build) points
an existing Run value or LaunchAgent plist that starts another COZONE binary / moved ``.app``
bundle at the executable that is running now.  Source runs never touch startup configuration.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import posixpath
import re
import sys

from .external_test_profile import external_test_active
from .legacy_names import LEGACY_APP_NAME, LEGACY_PACKAGE, LEGACY_RUN_VALUE

try:
    import winreg
except ImportError:  # pragma: no cover - not Windows
    winreg = None  # type: ignore[assignment]

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "COZONE"
LAUNCH_AGENT_LABEL = "com.cozone.app"
TRAY_FLAG = "--tray"

_log = logging.getLogger("cozone.autostart")


def _user_home() -> Path:
    home = Path.home()
    if os.name == "nt" and sys.platform == "darwin":
        env_home = os.environ.get("HOME", "").strip()
        env_up = os.environ.get("USERPROFILE", "").strip()
        if env_home and env_up and home == Path(env_up) and env_home != env_up:
            return Path(env_home)
    return home


def _launch_agent_path() -> Path:
    """Return ``~/Library/LaunchAgents/com.cozone.app.plist``."""
    return _user_home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"


def program_arguments() -> list[str]:
    """The ``ProgramArguments`` list written to the macOS LaunchAgent plist."""
    if getattr(sys, "frozen", False):
        return [sys.executable, TRAY_FLAG]
    return [sys.executable, "-m", "cozone", TRAY_FLAG]


def command() -> str:
    """The command line written to the Run key."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" {TRAY_FLAG}'
    return f'"{sys.executable}" -m cozone {TRAY_FLAG}'


def _darwin_read_plist_args() -> list[str]:
    if external_test_active():
        return []
    plist_path = _launch_agent_path()
    try:
        if plist_path.is_symlink() or not plist_path.is_file():
            return []
        import plistlib

        data = plistlib.loads(plist_path.read_bytes())
        if not isinstance(data, dict) or data.get("RunAtLoad") is not True:
            return []
        args = data.get("ProgramArguments")
        if (
            not isinstance(args, list)
            or not args
            or not all(isinstance(item, str) for item in args)
            or not args[0].strip()
        ):
            return []
        return list(args)
    except Exception:  # noqa: BLE001 - plist trouble must never break settings
        return []


def _registered(name: str) -> str:
    if winreg is None or external_test_active():
        return ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as k:
            value, _kind = winreg.QueryValueEx(k, name)
        return str(value or "")
    except OSError:
        return ""
    except Exception:  # noqa: BLE001 - registry trouble must never break settings
        return ""


def current_command() -> str:
    """The current startup command (Windows Run value or macOS LaunchAgent)."""
    if sys.platform == "darwin":
        args = _darwin_read_plist_args()
        if not args:
            return ""
        head = f'"{args[0]}"'
        return f"{head} {' '.join(args[1:])}" if len(args) > 1 else head
    current = _registered(VALUE_NAME)
    if current:
        return current
    old = _registered(LEGACY_RUN_VALUE)
    return old if _owned_legacy_command(old) else ""


def is_enabled() -> bool:
    return bool(current_command())


def set_enabled(enabled: bool) -> bool:
    """Write (or remove) the startup entry.  Returns True when state now matches ``enabled``."""
    if sys.platform == "darwin":
        if external_test_active():
            return False
        plist_path = _launch_agent_path()
        try:
            if enabled:
                plist_path.parent.mkdir(parents=True, exist_ok=True)
                payload = {
                    "Label": LAUNCH_AGENT_LABEL,
                    "ProgramArguments": program_arguments(),
                    "RunAtLoad": True,
                    "ProcessType": "Interactive",
                }
                import plistlib

                raw = plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)
                tmp = plist_path.with_name(f".{plist_path.name}.{os.getpid()}.tmp")
                try:
                    tmp.write_bytes(raw)
                    os.chmod(tmp, 0o644)
                    os.replace(tmp, plist_path)
                    os.chmod(plist_path, 0o644)
                except Exception:
                    try:
                        if tmp.exists():
                            tmp.unlink()
                    except OSError:
                        pass
                    raise
            else:
                try:
                    plist_path.unlink()
                except FileNotFoundError:
                    pass
            return True
        except Exception:  # noqa: BLE001
            return False

    if winreg is None or external_test_active():
        return False
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE | winreg.KEY_READ) as k:
            if enabled:
                winreg.SetValueEx(k, VALUE_NAME, 0, winreg.REG_SZ, command())
            else:
                try:
                    winreg.DeleteValue(k, VALUE_NAME)
                except FileNotFoundError:
                    pass
            try:
                old, _kind = winreg.QueryValueEx(k, LEGACY_RUN_VALUE)
                if _owned_legacy_command(str(old)):
                    winreg.DeleteValue(k, LEGACY_RUN_VALUE)
            except FileNotFoundError:
                pass
        return True
    except Exception:  # noqa: BLE001
        return False


def exe_of(cmd: str) -> str:
    """The program of a Run command line: ``"C:\\a b\\COZONE.exe" --tray`` -> ``C:\\a b\\COZONE.exe``."""
    s = (cmd or "").strip()
    if s.startswith('"'):
        end = s.find('"', 1)
        return s[1:end] if end > 0 else s[1:]
    return s.split()[0] if s else ""


def _same_file(a: str, b: str) -> bool:
    return bool(a) and bool(b) and os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _same_darwin_path(a: str, b: str) -> bool:
    if not a or not b:
        return False
    na = posixpath.normpath(a.replace("\\", "/"))
    nb = posixpath.normpath(b.replace("\\", "/"))
    return na == nb


def _owned_legacy_command(value: str) -> bool:
    executable = exe_of(value)
    if not executable:
        return False
    remainder = value.strip().removeprefix(f'"{executable}"')
    if remainder == value.strip():
        remainder = remainder.removeprefix(executable)
    flags = remainder.split()
    if _same_file(executable, sys.executable):
        return flags == [TRAY_FLAG] if getattr(sys, "frozen", False) else flags == ["-m", LEGACY_PACKAGE, TRAY_FLAG]
    if flags != [TRAY_FLAG]:
        return False
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        return False
    candidate = Path(executable)
    if not candidate.is_absolute() or candidate.name.casefold() not in ("cozone.exe", LEGACY_PACKAGE + ".exe"):
        return False
    if candidate.parent.name.casefold() not in ("cozone", LEGACY_APP_NAME.casefold()):
        return False
    install = candidate.parent.parent
    return (bool(re.fullmatch(r"COZONE-v0\.\d+\.\d+", install.name, re.IGNORECASE))
            and _same_file(str(install.parent), str(Path(local) / "Programs")))


def refresh_command(enabled: bool = True) -> bool:
    """Packaged build, at start-up: when 开机自启 is on (``enabled`` = the setting, and the startup
    entry exists) but starts another COZONE binary / moved ``.app``, rewrite it to start this one.
    Returns True when the entry was rewritten.  A missing entry is left missing; source runs, an
    entry that already names this binary, and registry / plist errors change nothing."""
    if sys.platform == "darwin":
        if not getattr(sys, "frozen", False) or not enabled or external_test_active():
            return False
        args = _darwin_read_plist_args()
        if not args:
            return False
        old = args[0]
        if _same_darwin_path(old, sys.executable) and args == program_arguments():
            return False
        ok = set_enabled(True)
        if ok:
            _log.info("开机自启原路径为 %s，已改为当前版本：%s", old, sys.executable)
        else:
            _log.warning("开机自启仍指向 %s，切换到当前版本失败", old)
        return ok

    if not getattr(sys, "frozen", False) or not enabled or winreg is None:
        return False
    cur = current_command()
    if not cur:
        return False
    old = exe_of(cur)
    if _same_file(old, sys.executable) and not _owned_legacy_command(_registered(LEGACY_RUN_VALUE)):
        return False
    ok = set_enabled(True)
    if ok:
        _log.info("开机自启原路径为 %s，已改为当前版本：%s", old or cur, sys.executable)
    else:
        _log.warning("开机自启仍指向 %s，切换到当前版本失败", old or cur)
    return ok
