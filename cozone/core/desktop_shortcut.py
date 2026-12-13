"""Desktop shortcut for the copy of COZONE the user actually runs (Windows).

Testers who unzipped a package and then used the in-app updater could not find the program
again: nothing on the desktop pointed at it, and the updater only refreshed a shortcut that
already existed. This module

* finds the real desktop and local application data folders through the shell (an external
  test profile redirects ``USERPROFILE`` / ``LOCALAPPDATA`` for the process, the shell does not
  follow that redirect);
* decides which shortcut may be written without taking over one that points at another
  working copy (``plan_shortcut``);
* reads and writes ``.lnk`` files through ``WScript.Shell``;
* provides the same decision as a PowerShell function for the update helper scripts, which run
  after this process has exited.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Callable

PRIMARY_NAME = "COZONE 最新版.lnk"
SECONDARY_NAME = "COZONE.lnk"

_FOLDERID_DESKTOP = "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}"
_FOLDERID_LOCAL_APPDATA = "{F1B32785-6FBA-4FCF-9D55-7B8E7F157091}"
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_PS_TIMEOUT_S = 20
_STATE_FILE = "install_state.json"


@dataclass(frozen=True)
class ShortcutInfo:
    target: str
    workdir: str
    args: str


@dataclass(frozen=True)
class ShortcutPlan:
    path: Path | None
    action: str  # create | repair | retarget | keep | skip
    reason: str

    @property
    def writes(self) -> bool:
        return self.path is not None and self.action in ("create", "repair", "retarget")


@dataclass(frozen=True)
class ShortcutResult:
    path: Path | None
    action: str
    reason: str
    desktop: Path | None = None
    error: str = ""


def _known_folder(guid_text: str) -> Path | None:
    if os.name != "nt":
        return None
    try:
        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_uint32),
                ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        guid = _GUID()
        ctypes.oledll.ole32.CLSIDFromString(ctypes.c_wchar_p(guid_text), ctypes.byref(guid))
        out = ctypes.c_wchar_p()
        ctypes.oledll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out))
        try:
            value = out.value
        finally:
            ctypes.windll.ole32.CoTaskMemFree(out)
    except (OSError, AttributeError, ValueError):
        return None
    return Path(value) if value else None


def _shell_folder(value_name: str) -> Path | None:
    """Expanded per-user folder recorded by Explorer (independent of this process's environment)."""
    if os.name != "nt":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders"
        ) as key:
            value, _kind = winreg.QueryValueEx(key, value_name)
    except (OSError, ImportError):
        return None
    text = str(value or "").strip()
    return Path(text) if text and "%" not in text else None


def _test_profile_active() -> bool:
    return os.environ.get("OG_EXTERNAL_TEST_PROFILE") == "1"


def desktop_dir() -> Path | None:
    """The user's real desktop (``COZONE_DESKTOP_DIR`` overrides it, for tests and scripts).

    The shell expands some known folders from this process's environment, which an external
    test profile redirects; the folder recorded by Explorer is used first in that case.
    """
    override = str(os.environ.get("COZONE_DESKTOP_DIR") or "").strip()
    if override:
        return Path(override)
    if _test_profile_active():
        recorded = _shell_folder("Desktop")
        if recorded is not None:
            return recorded
        real_home = str(os.environ.get("OG_REAL_USERPROFILE") or "").strip()
        if real_home and Path(real_home, "Desktop").is_dir():
            return Path(real_home, "Desktop")
    return _known_folder(_FOLDERID_DESKTOP)


def real_local_appdata() -> Path | None:
    """``%LOCALAPPDATA%`` of the user, also while an external test profile redirects it."""
    if _test_profile_active():
        saved = str(os.environ.get("OG_REAL_LOCALAPPDATA") or "").strip()
        if saved:
            return Path(saved)
        recorded = _shell_folder("Local AppData")
        if recorded is not None:
            return recorded
    env = str(os.environ.get("LOCALAPPDATA") or "").strip()
    if env:
        return Path(env)
    return _known_folder(_FOLDERID_LOCAL_APPDATA)


def default_install_dir() -> Path | None:
    """The fixed "latest version" install folder used by the installer and the desktop shortcut."""
    local = real_local_appdata()
    return (local / "Programs" / "COZONE") if local is not None else None


def same_path(a: str | os.PathLike | None, b: str | os.PathLike | None) -> bool:
    if not a or not b:
        return False
    try:
        left = os.path.normcase(os.path.abspath(os.fspath(a))).rstrip("\\/")
        right = os.path.normcase(os.path.abspath(os.fspath(b))).rstrip("\\/")
    except (TypeError, ValueError):
        return False
    return left == right


# WScript.Shell cannot open or save a .lnk whose path has characters outside the ANSI code page
# (e.g. a desktop folder named in another language). The link is built under an ASCII temp name
# and moved into place; targets with any characters are fine.
_PS_TEMP_LNK = (
    "function New-CozoneTempLnk { "
    "$base = [IO.Path]::GetTempPath(); "
    "if ($base -notmatch '^[\\x20-\\x7e]+$') { $base = Join-Path $env:SystemRoot 'Temp' }; "
    "return (Join-Path $base ('cozone-' + [Guid]::NewGuid().ToString('N') + '.lnk')) }; "
)


def _run_ps(code: str, env_extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(env_extra)
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=_PS_TIMEOUT_S,
        check=False,
        creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


def read_shortcut(lnk_path: Path) -> ShortcutInfo | None:
    """Read back ``lnk_path`` (``None`` when it is missing or unreadable)."""
    if os.name != "nt" or not Path(lnk_path).is_file():
        return None
    code = (
        "$ErrorActionPreference = 'Stop'; "
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
        + _PS_TEMP_LNK
        + "$tmp = New-CozoneTempLnk; "
        "Copy-Item -LiteralPath $env:CZ_LNK -Destination $tmp -Force; "
        "try { $s = (New-Object -ComObject WScript.Shell).CreateShortcut($tmp); "
        "@{ t = [string]$s.TargetPath; w = [string]$s.WorkingDirectory; a = [string]$s.Arguments } "
        "| ConvertTo-Json -Compress } finally { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }"
    )
    try:
        proc = _run_ps(code, {"CZ_LNK": str(lnk_path)})
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout.strip() or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return ShortcutInfo(str(data.get("t") or ""), str(data.get("w") or ""), str(data.get("a") or ""))


def write_shortcut(lnk_path: Path, target_exe: Path, *, args: str = "") -> None:
    """Create or overwrite ``lnk_path`` so it starts ``target_exe`` from its own folder."""
    if os.name != "nt":
        raise OSError("desktop shortcuts are only written on Windows")
    code = (
        "$ErrorActionPreference = 'Stop'; "
        + _PS_TEMP_LNK
        + "$tmp = New-CozoneTempLnk; "
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($tmp); "
        "$s.TargetPath = $env:CZ_EXE; "
        "$s.WorkingDirectory = $env:CZ_DIR; "
        "$s.Arguments = $env:CZ_ARGS; "
        "$s.IconLocation = \"$($env:CZ_EXE),0\"; "
        "$s.Description = 'COZONE'; "
        "$s.Save(); "
        "Move-Item -LiteralPath $tmp -Destination $env:CZ_LNK -Force"
    )
    target = Path(target_exe)
    try:
        proc = _run_ps(
            code,
            {"CZ_LNK": str(lnk_path), "CZ_EXE": str(target), "CZ_DIR": str(target.parent), "CZ_ARGS": str(args or "")},
        )
    except subprocess.SubprocessError as exc:
        raise OSError(f"写入快捷方式超时：{exc}") from exc
    if proc.returncode != 0 or not Path(lnk_path).is_file():
        raise OSError((proc.stderr or proc.stdout or "WScript.Shell 未能保存快捷方式").strip()[:300])


def _link_state(
    lnk: Path,
    target_exe: Path,
    previous_exe: Path | None,
    reader: Callable[[Path], ShortcutInfo | None],
) -> str:
    if not lnk.is_file():
        return "missing"
    info = reader(lnk)
    tgt = info.target if info is not None else ""
    if not tgt or not Path(tgt).is_file():
        return "dangling"
    if same_path(tgt, target_exe):
        return "same"
    if previous_exe is not None and same_path(tgt, previous_exe):
        return "previous"
    return "other"


_STATE_ACTIONS = {"missing": "create", "dangling": "repair", "same": "keep", "previous": "retarget"}


def plan_shortcut(
    desktop: Path,
    target_exe: Path,
    *,
    previous_exe: Path | None = None,
    default_dir: Path | None = None,
    allow_secondary: bool = True,
    reader: Callable[[Path], ShortcutInfo | None] = read_shortcut,
) -> ShortcutPlan:
    """Decide which desktop shortcut should point at ``target_exe``.

    ``COZONE 最新版.lnk`` is used when it is missing, broken, already points here, points at the
    copy this one replaced (``previous_exe``), or when ``target_exe`` lives in the fixed install
    folder. A primary shortcut that starts another working copy is never taken over; then
    ``COZONE.lnk`` is used under the same rules (only when ``allow_secondary``).
    """
    primary = Path(desktop) / PRIMARY_NAME
    state = _link_state(primary, target_exe, previous_exe, reader)
    if state != "other":
        return ShortcutPlan(primary, _STATE_ACTIONS[state], state)
    if default_dir is not None and same_path(Path(target_exe).parent, default_dir):
        return ShortcutPlan(primary, "retarget", "default-install")
    if not allow_secondary:
        return ShortcutPlan(None, "skip", "primary-points-elsewhere")
    secondary = Path(desktop) / SECONDARY_NAME
    state2 = _link_state(secondary, target_exe, previous_exe, reader)
    if state2 != "other":
        return ShortcutPlan(secondary, _STATE_ACTIONS[state2], state2)
    return ShortcutPlan(None, "skip", "both-point-elsewhere")


def ensure_desktop_shortcut(
    target_exe: Path,
    *,
    args: str = "",
    previous_exe: Path | None = None,
    allow_secondary: bool = True,
    desktop: Path | None = None,
    reader: Callable[[Path], ShortcutInfo | None] = read_shortcut,
    writer: Callable[..., None] = write_shortcut,
) -> ShortcutResult:
    """Make sure a desktop shortcut starts ``target_exe``; never raises."""
    desk = Path(desktop) if desktop is not None else desktop_dir()
    if desk is None or not desk.is_dir():
        return ShortcutResult(None, "skip", "no-desktop", desk)
    target = Path(target_exe)
    if not target.is_file():
        return ShortcutResult(None, "skip", "missing-target", desk)
    plan = plan_shortcut(
        desk,
        target,
        previous_exe=previous_exe,
        default_dir=default_install_dir(),
        allow_secondary=allow_secondary,
        reader=reader,
    )
    if not plan.writes:
        return ShortcutResult(plan.path, plan.action, plan.reason, desk)
    try:
        writer(plan.path, target, args=args)
    except OSError as exc:
        return ShortcutResult(plan.path, "failed", plan.reason, desk, error=str(exc))
    return ShortcutResult(plan.path, plan.action, plan.reason, desk)


OPT_OUT_NAME = ".desktop-shortcut-off"


def shortcut_opted_out(install_dir: Path) -> bool:
    """The user unticked "create desktop shortcut" in the update installer for this install folder."""
    return (Path(install_dir) / OPT_OUT_NAME).is_file()


def set_shortcut_opt_out(install_dir: Path, opted_out: bool) -> None:
    marker = Path(install_dir) / OPT_OUT_NAME
    try:
        if opted_out:
            marker.write_text("1", encoding="utf-8")
        elif marker.exists():
            marker.unlink()
    except OSError:
        pass


def auto_shortcut_allowed() -> bool:
    """Only a packaged Windows build started by a person repairs the desktop on its own."""
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return False
    if os.environ.get("COZONE_NO_DESKTOP_SHORTCUT") == "1" or os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return str(os.environ.get("QT_QPA_PLATFORM") or "").strip().lower() not in ("offscreen", "minimal")


def record_launch(state_dir: Path, version: str, exe: Path) -> dict | None:
    """Remember this launch; return the previous record (``None`` on the first launch)."""
    path = Path(state_dir) / _STATE_FILE
    previous: dict | None = None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            previous = data
    except (OSError, ValueError):
        previous = None
    record = {"version": str(version), "exe": str(exe)}
    if previous != record:
        try:
            from .durable import atomic_write_json

            Path(state_dir).mkdir(parents=True, exist_ok=True)
            atomic_write_json(path, record)
        except (OSError, TypeError, ValueError):
            pass
    return previous


# PowerShell twin of ``plan_shortcut`` + ``write_shortcut`` for the update helper scripts (they
# run after the application has exited). Kept literal so the helper does not depend on Python.
PS_ENSURE_FUNCTION = (
    "function Test-CozoneSame([string]$A, [string]$B) {\r\n"
    "    if (-not $A -or -not $B) { return $false }\r\n"
    "    try { return ([IO.Path]::GetFullPath($A).TrimEnd('\\') -ieq [IO.Path]::GetFullPath($B).TrimEnd('\\')) }\r\n"
    "    catch { return $false }\r\n"
    "}\r\n"
    "function New-CozoneTempLnk {\r\n"
    "    $base = [IO.Path]::GetTempPath()\r\n"
    "    if ($base -notmatch '^[\\x20-\\x7e]+$') { $base = Join-Path $env:SystemRoot 'Temp' }\r\n"
    "    return (Join-Path $base ('cozone-' + [Guid]::NewGuid().ToString('N') + '.lnk'))\r\n"
    "}\r\n"
    "function Get-CozoneLinkTarget($Wsh, [string]$Lnk) {\r\n"
    "    $tmp = New-CozoneTempLnk\r\n"
    "    try {\r\n"
    "        Copy-Item -LiteralPath $Lnk -Destination $tmp -Force\r\n"
    "        return [string]$Wsh.CreateShortcut($tmp).TargetPath\r\n"
    "    } catch { return '' } finally { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }\r\n"
    "}\r\n"
    "function Get-CozoneLinkState($Wsh, [string]$Lnk, [string]$TargetExe, [string]$PreviousExe) {\r\n"
    "    if (-not (Test-Path -LiteralPath $Lnk -PathType Leaf)) { return 'missing' }\r\n"
    "    $t = Get-CozoneLinkTarget $Wsh $Lnk\r\n"
    "    if (-not $t -or -not (Test-Path -LiteralPath $t -PathType Leaf)) { return 'dangling' }\r\n"
    "    if (Test-CozoneSame $t $TargetExe) { return 'same' }\r\n"
    "    if ($PreviousExe -and (Test-CozoneSame $t $PreviousExe)) { return 'previous' }\r\n"
    "    return 'other'\r\n"
    "}\r\n"
    "function Set-CozoneShortcut([string]$DesktopDir, [string]$TargetExe, [string]$TargetDir, "
    "[string]$PreviousExe, [string]$DefaultDir, [string]$ShortcutArgs) {\r\n"
    "    if (-not $DesktopDir) { $DesktopDir = [Environment]::GetFolderPath('Desktop') }\r\n"
    "    if (-not $DesktopDir -or -not (Test-Path -LiteralPath $DesktopDir -PathType Container)) { return '' }\r\n"
    "    $wsh = New-Object -ComObject WScript.Shell\r\n"
    f"    $primary = Join-Path $DesktopDir '{PRIMARY_NAME}'\r\n"
    "    $pick = $null\r\n"
    "    if ((Get-CozoneLinkState $wsh $primary $TargetExe $PreviousExe) -ne 'other') { $pick = $primary }\r\n"
    "    elseif ($DefaultDir -and (Test-CozoneSame $TargetDir $DefaultDir)) { $pick = $primary }\r\n"
    "    else {\r\n"
    f"        $secondary = Join-Path $DesktopDir '{SECONDARY_NAME}'\r\n"
    "        if ((Get-CozoneLinkState $wsh $secondary $TargetExe $PreviousExe) -ne 'other') { $pick = $secondary }\r\n"
    "    }\r\n"
    "    if (-not $pick) { return '' }\r\n"
    "    $tmp = New-CozoneTempLnk\r\n"
    "    $sc = $wsh.CreateShortcut($tmp)\r\n"
    "    $sc.TargetPath = $TargetExe\r\n"
    "    $sc.WorkingDirectory = $TargetDir\r\n"
    "    $sc.Arguments = $ShortcutArgs\r\n"
    "    $sc.IconLocation = \"$TargetExe,0\"\r\n"
    "    $sc.Description = 'COZONE'\r\n"
    "    $sc.Save()\r\n"
    "    Move-Item -LiteralPath $tmp -Destination $pick -Force\r\n"
    "    return $pick\r\n"
    "}\r\n"
)
