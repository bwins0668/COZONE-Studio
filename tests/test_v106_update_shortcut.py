"""v1.0.6: after an in-app update (or a fresh unzip) the desktop always has a working shortcut.

Tester feedback on v1.0.4: "下完桌面没有快捷方式，还是要找，我不知道下哪了" - the updater swapped the
unzipped copy in place and only refreshed a shortcut that already existed, so nothing pointed at
the program afterwards and nobody said where it was.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import sys

import pytest

from cozone.core import app_updater, desktop_shortcut as ds
from cozone.core.app_updater import make_minimal_pe_bytes

WINDOWS = os.name == "nt"


def _reader(table: dict[str, str]):
    def read(lnk: Path):
        target = table.get(Path(lnk).name)
        return ds.ShortcutInfo(target, str(Path(target).parent), "") if target is not None else None

    return read


def _touch(path: Path, data: bytes = b"MZ") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# ---------------------------------------------------------------------------- decision rules


def test_plan_creates_primary_when_desktop_has_no_shortcut(tmp_path: Path) -> None:
    desk = tmp_path / "Desktop"
    desk.mkdir()
    exe = _touch(tmp_path / "Downloads" / "COZONE" / "COZONE.exe")
    plan = ds.plan_shortcut(desk, exe, reader=_reader({}))
    assert plan.path == desk / ds.PRIMARY_NAME
    assert plan.action == "create" and plan.writes


def test_plan_repairs_broken_primary_and_keeps_matching_one(tmp_path: Path) -> None:
    desk = tmp_path / "Desktop"
    exe = _touch(tmp_path / "app" / "COZONE.exe")
    _touch(desk / ds.PRIMARY_NAME, b"lnk")
    gone = tmp_path / "deleted" / "COZONE.exe"
    plan = ds.plan_shortcut(desk, exe, reader=_reader({ds.PRIMARY_NAME: str(gone)}))
    assert (plan.path, plan.action) == (desk / ds.PRIMARY_NAME, "repair")
    plan = ds.plan_shortcut(desk, exe, reader=_reader({ds.PRIMARY_NAME: str(exe)}))
    assert plan.action == "keep" and not plan.writes


def test_plan_retargets_primary_from_replaced_copy_or_for_default_install(tmp_path: Path) -> None:
    desk = tmp_path / "Desktop"
    _touch(desk / ds.PRIMARY_NAME, b"lnk")
    old = _touch(tmp_path / "Programs" / "COZONE-v1.0.4" / "COZONE" / "COZONE.exe")
    new = _touch(tmp_path / "Programs" / "COZONE-v1.0.6" / "COZONE" / "COZONE.exe")
    plan = ds.plan_shortcut(desk, new, previous_exe=old, reader=_reader({ds.PRIMARY_NAME: str(old)}))
    assert (plan.path, plan.action) == (desk / ds.PRIMARY_NAME, "retarget")

    other = _touch(tmp_path / "elsewhere" / "COZONE.exe")
    fixed = _touch(tmp_path / "Programs" / "COZONE" / "COZONE.exe")
    plan = ds.plan_shortcut(
        desk, fixed, default_dir=fixed.parent, reader=_reader({ds.PRIMARY_NAME: str(other)})
    )
    assert (plan.path, plan.action) == (desk / ds.PRIMARY_NAME, "retarget")


def test_plan_never_takes_over_a_primary_that_starts_another_working_copy(tmp_path: Path) -> None:
    desk = tmp_path / "Desktop"
    _touch(desk / ds.PRIMARY_NAME, b"lnk")
    installed = _touch(tmp_path / "Programs" / "COZONE" / "COZONE.exe")
    portable = _touch(tmp_path / "Downloads" / "COZONE" / "COZONE.exe")
    table = {ds.PRIMARY_NAME: str(installed)}
    plan = ds.plan_shortcut(desk, portable, reader=_reader(table))
    assert (plan.path, plan.action) == (desk / ds.SECONDARY_NAME, "create")
    plan = ds.plan_shortcut(desk, portable, allow_secondary=False, reader=_reader(table))
    assert plan.action == "skip" and plan.path is None
    _touch(desk / ds.SECONDARY_NAME, b"lnk")
    table[ds.SECONDARY_NAME] = str(installed)
    plan = ds.plan_shortcut(desk, portable, reader=_reader(table))
    assert plan.action == "skip" and plan.path is None


def test_ensure_reports_failure_without_raising(tmp_path: Path) -> None:
    desk = tmp_path / "Desktop"
    desk.mkdir()
    exe = _touch(tmp_path / "app" / "COZONE.exe")

    def broken_writer(*_a, **_kw):
        raise OSError("disk full")

    res = ds.ensure_desktop_shortcut(exe, desktop=desk, reader=_reader({}), writer=broken_writer)
    assert res.action == "failed" and "disk full" in res.error
    res = ds.ensure_desktop_shortcut(tmp_path / "missing.exe", desktop=desk, reader=_reader({}))
    assert res.action == "skip" and res.reason == "missing-target"
    res = ds.ensure_desktop_shortcut(exe, desktop=tmp_path / "no-desktop", reader=_reader({}))
    assert res.action == "skip" and res.reason == "no-desktop"


def test_auto_repair_only_in_packaged_builds_started_by_a_person(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COZONE_NO_DESKTOP_SHORTCUT", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert ds.auto_shortcut_allowed() is False
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert ds.auto_shortcut_allowed() is WINDOWS
    monkeypatch.setenv("COZONE_NO_DESKTOP_SHORTCUT", "1")
    assert ds.auto_shortcut_allowed() is False
    monkeypatch.delenv("COZONE_NO_DESKTOP_SHORTCUT")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    assert ds.auto_shortcut_allowed() is False


def test_record_launch_returns_previous_version(tmp_path: Path) -> None:
    exe = tmp_path / "COZONE.exe"
    assert ds.record_launch(tmp_path, "1.0.4", exe) is None
    prev = ds.record_launch(tmp_path, "1.0.6", exe)
    assert prev == {"version": "1.0.4", "exe": str(exe)}
    assert ds.record_launch(tmp_path, "1.0.6", exe)["version"] == "1.0.6"


def test_desktop_entry_message_names_version_and_folder() -> None:
    from cozone.gui.studio.window import desktop_entry_message

    created = ds.ShortcutResult(Path("x.lnk"), "create", "missing")
    kept = ds.ShortcutResult(Path("x.lnk"), "keep", "same")
    folder = Path("D:/Apps/COZONE")
    msg = desktop_entry_message({"version": "1.0.4"}, created, "1.0.6", folder)
    assert "已更新到 v1.0.6" in msg and "桌面已添加快捷方式" in msg and str(folder) in msg
    assert desktop_entry_message({"version": "1.0.6"}, kept, "1.0.6", folder) == ""
    assert "已更新到 v1.0.6" in desktop_entry_message({"version": "1.0.4"}, kept, "1.0.6", folder)
    assert "桌面已添加快捷方式" in desktop_entry_message(None, created, "1.0.6", folder)


# ---------------------------------------------------------------------------- test profile


def test_external_test_profile_remembers_real_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cozone.core import external_test_profile as etp

    real_local = tmp_path / "RealLocal"
    real_home = tmp_path / "RealHome"
    for name in ("APPDATA", "HOME", "TEMP", "TMP", "TMPDIR", "OG_DISABLE_BRIDGE"):
        monkeypatch.setenv(name, str(tmp_path / "keep" / name))
    monkeypatch.setenv("LOCALAPPDATA", str(real_local))
    monkeypatch.setenv("USERPROFILE", str(real_home))
    monkeypatch.delenv("OG_EXTERNAL_TEST_PROFILE", raising=False)
    monkeypatch.delenv("OG_REAL_LOCALAPPDATA", raising=False)
    monkeypatch.delenv("OG_REAL_USERPROFILE", raising=False)
    monkeypatch.setattr(etp.tempfile, "tempdir", etp.tempfile.tempdir)
    etp.activate_external_test_profile()
    assert os.environ["OG_EXTERNAL_TEST_PROFILE"] == "1"
    assert os.environ["OG_REAL_LOCALAPPDATA"] == str(real_local)
    assert os.environ["OG_REAL_USERPROFILE"] == str(real_home)
    assert Path(os.environ["LOCALAPPDATA"]).is_relative_to(real_local / "COZONE-Test")
    assert ds.real_local_appdata() == real_local
    assert ds.default_install_dir() == real_local / "Programs" / "COZONE"


def test_test_profile_update_keeps_real_install_folder_and_profile_shortcut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_local = tmp_path / "RealLocal"
    monkeypatch.setenv("OG_EXTERNAL_TEST_PROFILE", "1")
    monkeypatch.setenv("OG_REAL_LOCALAPPDATA", str(real_local))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Redirected" / "LocalAppData"))
    monkeypatch.setenv("COZONE_DESKTOP_DIR", str(tmp_path / "Desktop"))
    staged = _touch(tmp_path / "staged" / "COZONE" / "COZONE.exe").parent

    portable_exe = _touch(tmp_path / "Downloads" / "COZONE" / "COZONE.exe")
    res = app_updater.apply_staged_update(
        staged, version="1.0.6", current_exe=portable_exe, pid=999999, dry_run=True, sys_platform="win32"
    )
    text = Path(res["script_path"]).read_text(encoding="utf-8-sig")
    assert res["mode"] == "portable"
    assert "$ShortcutArgs = '--test-profile'" in text
    assert f"$ShortcutDefaultDir = '{real_local / 'Programs' / 'COZONE'}'" in text
    assert f"$ShortcutDesktop = '{tmp_path / 'Desktop'}'" in text
    assert "Set-CozoneShortcut" in text and ds.PRIMARY_NAME in text

    std = app_updater.apply_staged_update(
        staged, version="1.0.6", current_exe=None, pid=999999, dry_run=True, sys_platform="win32"
    )
    assert std["target_dir"] == str(real_local / "Programs" / "COZONE-v1.0.6" / "COZONE")
    assert app_updater.planned_update_target("1.0.6", current_exe=portable_exe, sys_platform="win32") == {
        "mode": "portable",
        "target_dir": str(portable_exe.resolve().parent),
        "target_exe": str(portable_exe.resolve().parent / "COZONE.exe"),
    }
    assert app_updater.planned_update_target("1.0.6", current_exe=portable_exe, sys_platform="win32", setup=True) == {
        "mode": "setup",
        "target_dir": str(portable_exe.resolve().parent),
        "target_exe": str(portable_exe.resolve().parent / "COZONE.exe"),
    }
    assert app_updater.planned_update_target("1.0.6", current_exe=None, sys_platform="win32", setup=True) == {
        "mode": "setup",
        "target_dir": str(real_local / "Programs" / "COZONE"),
        "target_exe": str(real_local / "Programs" / "COZONE" / "COZONE.exe"),
    }


# ---------------------------------------------------------------------------- real Windows runs


pytestmark_win = pytest.mark.skipif(not WINDOWS, reason="WScript.Shell shortcuts are Windows-only")


@pytestmark_win
def test_write_and_read_back_real_shortcut(tmp_path: Path) -> None:
    desk = tmp_path / "桌面 Desktop"
    desk.mkdir()
    exe = _touch(tmp_path / "程序 dir" / "COZONE" / "COZONE.exe")
    res = ds.ensure_desktop_shortcut(exe, args="--test-profile", desktop=desk)
    assert res.action == "create" and res.path == desk / ds.PRIMARY_NAME
    info = ds.read_shortcut(res.path)
    assert info is not None
    assert ds.same_path(info.target, exe)
    assert ds.same_path(info.workdir, exe.parent)
    assert info.args == "--test-profile"
    again = ds.ensure_desktop_shortcut(exe, args="--test-profile", desktop=desk)
    assert again.action == "keep"


def _run_script(script: str, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script, "-SkipLaunch", *extra],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,
    )


@pytestmark_win
def test_portable_update_without_any_shortcut_creates_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The reported case: unzipped copy, no shortcut, in-app update -> desktop shortcut exists."""
    monkeypatch.delenv("OG_EXTERNAL_TEST_PROFILE", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    desk = tmp_path / "Desktop"
    desk.mkdir()
    install = _touch(tmp_path / "Downloads" / "COZONE-win64-v1.0.4" / "COZONE" / "COZONE.exe", b"OLD").parent
    staged = _touch(tmp_path / "Local" / "Temp" / "og" / "app_update" / "s" / "COZONE" / "COZONE.exe", b"NEW").parent
    res = app_updater.apply_staged_update(
        staged, version="1.0.6", current_exe=install / "COZONE.exe", pid=999999, dry_run=True, sys_platform="win32"
    )
    proc = _run_script(res["script_path"], "-DesktopDir", str(desk), "-RetryAttempts", "2", "-RetryDelayMs", "50")
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert (install / "COZONE.exe").read_bytes() == b"NEW"
    info = ds.read_shortcut(desk / ds.PRIMARY_NAME)
    assert info is not None and ds.same_path(info.target, install / "COZONE.exe")
    assert ds.same_path(info.workdir, install)
    assert not (desk / ds.SECONDARY_NAME).exists()


@pytestmark_win
def test_portable_update_keeps_shortcut_of_another_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OG_EXTERNAL_TEST_PROFILE", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    desk = tmp_path / "Desktop"
    desk.mkdir()
    installed = _touch(tmp_path / "Local" / "Programs" / "COZONE" / "COZONE.exe", b"INSTALLED")
    ds.write_shortcut(desk / ds.PRIMARY_NAME, installed)
    portable = _touch(tmp_path / "USB" / "COZONE" / "COZONE.exe", b"OLD").parent
    staged = _touch(tmp_path / "staging" / "COZONE" / "COZONE.exe", b"NEW").parent
    res = app_updater.apply_staged_update(
        staged, version="1.0.6", current_exe=portable / "COZONE.exe", pid=999999, dry_run=True, sys_platform="win32"
    )
    proc = _run_script(res["script_path"], "-DesktopDir", str(desk), "-RetryAttempts", "2", "-RetryDelayMs", "50")
    assert proc.returncode == 0, proc.stderr or proc.stdout
    primary = ds.read_shortcut(desk / ds.PRIMARY_NAME)
    secondary = ds.read_shortcut(desk / ds.SECONDARY_NAME)
    assert primary is not None and ds.same_path(primary.target, installed)
    assert secondary is not None and ds.same_path(secondary.target, portable / "COZONE.exe")


@pytestmark_win
def test_standard_update_moves_primary_to_new_version_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OG_EXTERNAL_TEST_PROFILE", raising=False)
    local = tmp_path / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    desk = tmp_path / "Desktop"
    desk.mkdir()
    old_exe = _touch(local / "Programs" / "COZONE-v1.0.4" / "COZONE" / "COZONE.exe", b"OLD")
    ds.write_shortcut(desk / ds.PRIMARY_NAME, old_exe)
    staged = _touch(tmp_path / "staging" / "COZONE" / "COZONE.exe", b"NEW").parent
    res = app_updater.apply_staged_update(
        staged, version="1.0.6", current_exe=old_exe, pid=999999, dry_run=True, sys_platform="win32"
    )
    assert res["mode"] == "standard"
    target_exe = Path(res["target_exe"])
    _touch(target_exe, b"NEW")
    proc = _run_script(res["script_path"], "-DesktopDir", str(desk), "-WaitSeconds", "1")
    assert proc.returncode == 0, proc.stderr or proc.stdout
    info = ds.read_shortcut(desk / ds.PRIMARY_NAME)
    assert info is not None and ds.same_path(info.target, target_exe)
    leftovers = sorted(p.name for p in desk.iterdir())
    assert leftovers == [ds.PRIMARY_NAME], leftovers


# ---------------------------------------------------------------------------- update dialog & setup EXE


def _setup_release_info(version: str = "1.0.6", current_version: str = "1.0.4", *, size: int = 1024):
    base = f"https://github.com/bwins0668/COZONE-Studio/releases/download/v{version}"
    exe_name = f"COZONE-Setup-win64-v{version}.exe"
    return app_updater._build_release_info(
        tag_name=f"v{version}",
        html_url=f"https://github.com/bwins0668/COZONE-Studio/releases/tag/v{version}",
        body="",
        published_at="2026-12-13T00:00:00Z",
        assets=[
            {"name": exe_name, "size": size, "browser_download_url": f"{base}/{exe_name}"},
            {"name": "SHA256SUMS-win64.txt", "size": 96, "browser_download_url": f"{base}/SHA256SUMS-win64.txt"},
        ],
        current_version=current_version,
        current_variant="full",
        sys_platform="win32",
        machine="AMD64",
    )


def test_update_dialog_says_where_the_program_will_be(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from PySide6.QtWidgets import QApplication

    from cozone.gui.studio import app_update_dialog as dlg_mod

    _app = QApplication.instance() or QApplication([])
    target = tmp_path / "Downloads" / "COZONE"
    seen_kw: list[dict] = []

    def fake_plan(version, **kw):
        seen_kw.append(dict(kw))
        return {"mode": "setup", "target_dir": str(target), "target_exe": str(target / "COZONE.exe")}

    monkeypatch.setattr(dlg_mod, "planned_update_target", fake_plan)
    info = _setup_release_info("1.0.6", "1.0.4")
    assert app_updater.is_windows_setup(info)
    assert info.full_asset_name == "COZONE-Setup-win64-v1.0.6.exe"
    dlg = dlg_mod.AppUpdateDialog(None, None, preloaded_info=info)
    try:
        assert seen_kw and seen_kw[-1].get("setup") is True
        assert not dlg.location_label.isHidden()
        text = dlg.location_label.text()
        assert str(target) in text and "更新后位置" in text and "安装窗口" in text
        assert dlg.shortcut_check.isChecked()
        if WINDOWS:
            assert not dlg.shortcut_check.isHidden()
    finally:
        dlg.done(0)
        dlg.deleteLater()


def test_setup_exe_launch_honors_desktop_shortcut_task_flags(tmp_path: Path) -> None:
    """Windows Setup EXE passes /TASKS=desktopicon vs /MERGETASKS=!desktopicon without touching target."""
    pe_bytes = make_minimal_pe_bytes(b"COZONE-SETUP-V106" * 32)
    pe_sha = hashlib.sha256(pe_bytes).hexdigest()
    exe_name = "COZONE-Setup-win64-v1.0.6.exe"
    info = _setup_release_info("1.0.6", "1.0.4", size=len(pe_bytes))
    routes = {
        info.sha256_url: f"{pe_sha}  {exe_name}\n".encode("utf-8"),
        info.full_asset_url: pe_bytes,
    }
    stage_root = tmp_path / "staging"
    target = tmp_path / "Downloads" / "COZONE"
    _touch(target / "COZONE.exe", b"OLD-EXE")
    _touch(target / "aggregation_sources.json", b'{"mine": true}')

    staged_exe = app_updater.download_and_stage_release(
        info,
        staging_root=stage_root,
        fetcher=lambda url, **_kw: routes[url],
        sys_platform="win32",
    )
    try:
        assert staged_exe == stage_root / "v1.0.6" / exe_name
        assert staged_exe.read_bytes() == pe_bytes

        launched_cmds: list[list[str]] = []

        def fake_launcher(cmd, **_kw):
            launched_cmds.append(list(cmd))

        res_on = app_updater.apply_staged_update(
            staged_exe,
            version="1.0.6",
            current_exe=target / "COZONE.exe",
            pid=4321,
            create_shortcut=True,
            sys_platform="win32",
            launcher=fake_launcher,
        )
        assert res_on["mode"] == "windows_setup"
        assert res_on["launched"] is True and res_on["should_exit"] is True
        assert res_on["create_shortcut"] is True
        cmd_on = launched_cmds[-1]
        assert cmd_on == res_on["argv"]
        assert cmd_on[0] == str(staged_exe.resolve())
        for flag in (
            "/CURRENTUSER",
            "/SILENT",
            "/SP-",
            "/NOCANCEL",
            "/CLOSEAPPLICATIONS",
            "/UPDATE",
            "/WAITPID=4321",
            f"/DIR={target.resolve()}",
            "/TASKS=desktopicon",
        ):
            assert flag in cmd_on, cmd_on
        assert "/MERGETASKS=!desktopicon" not in cmd_on

        res_off = app_updater.apply_staged_update(
            staged_exe,
            version="1.0.6",
            current_exe=target / "COZONE.exe",
            pid=4321,
            create_shortcut=False,
            sys_platform="win32",
            launcher=fake_launcher,
        )
        assert res_off["mode"] == "windows_setup"
        assert res_off["launched"] is True and res_off["should_exit"] is True
        assert res_off["create_shortcut"] is False
        cmd_off = launched_cmds[-1]
        assert "/MERGETASKS=!desktopicon" in cmd_off
        assert "/TASKS=desktopicon" not in cmd_off

        # Non-destructive handoff: existing install & custom sources remain untouched
        assert (target / "COZONE.exe").read_bytes() == b"OLD-EXE"
        assert (target / "aggregation_sources.json").read_bytes() == b'{"mine": true}'
    finally:
        app_updater.cleanup_staging_leftovers(stage_root)
