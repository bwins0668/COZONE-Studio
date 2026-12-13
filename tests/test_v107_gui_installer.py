"""v1.0.7: after the download the update opens a visible installer with a progress bar, leaves a desktop
shortcut by default and restarts the program by itself."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sys
import threading

import pytest

from cozone.core import app_updater, desktop_shortcut as ds, update_install as ui
from cozone.core.app_updater import make_minimal_pe_bytes
from cozone.core.update_install import InstallError, InstallPlan


def _touch(path: Path, data: bytes = b"MZ") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _staged(tmp_path: Path, tag: bytes = b"NEW", files: int = 12) -> Path:
    root = tmp_path / "staging" / "v1.0.7" / "extracted" / "COZONE"
    _touch(root / "COZONE.exe", tag + b"-EXE")
    for i in range(files):
        _touch(root / "_internal" / f"mod_{i:02d}.dat", tag + bytes([i]) * 2048)
    return root


def _install(tmp_path: Path, tag: bytes = b"OLD") -> Path:
    root = tmp_path / "Downloads" / "COZONE-v1.0.6" / "COZONE"
    _touch(root / "COZONE.exe", tag + b"-EXE")
    _touch(root / "_internal" / "old_only.dat", tag)
    _touch(root / "aggregation_sources.json", b'{"mine": true}')
    return root


def _setup_release_info(version: str = "1.0.7", current_version: str = "1.0.6", *, size: int = 1024):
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


def _stage_setup_exe(tmp_path: Path, *, version: str = "1.0.7", current_version: str = "1.0.6", payload: bytes = b"SETUP"):
    pe_bytes = make_minimal_pe_bytes(payload * 32)
    pe_sha = hashlib.sha256(pe_bytes).hexdigest()
    exe_name = f"COZONE-Setup-win64-v{version}.exe"
    info = _setup_release_info(version, current_version, size=len(pe_bytes))
    routes = {
        info.sha256_url: f"{pe_sha}  {exe_name}\n".encode("utf-8"),
        info.full_asset_url: pe_bytes,
    }
    stage_root = tmp_path / "setup_staging"
    staged_exe = app_updater.download_and_stage_release(
        info,
        staging_root=stage_root,
        fetcher=lambda url, **_kw: routes[url],
        sys_platform="win32",
    )
    return info, staged_exe, stage_root, pe_sha


def _plan(staged: Path, target: Path, **kw) -> InstallPlan:
    base = dict(
        version="1.0.7",
        staged_dir=str(staged),
        target_dir=str(target),
        mode="portable",
        previous_exe=str(target / "COZONE.exe"),
        wait_pid=0,
        preserved_files=list(app_updater.PRESERVED_INSTALL_CUSTOM_FILES),
        create_shortcut=True,
        desktop_dir="",
    )
    base.update(kw)
    return InstallPlan(**base)


class _Recorder:
    def __init__(self):
        self.events: list[tuple[str, int, str]] = []
        self.shortcuts: list[dict] = []
        self.launched: list[tuple[Path, Path]] = []

    def progress(self, step, pct, msg):
        self.events.append((step, pct, msg))

    def shortcut(self, exe, **kw):
        self.shortcuts.append({"exe": exe, **kw})
        return ds.ShortcutResult(Path("x.lnk"), "create", "missing")

    def launch(self, exe, cwd):
        self.launched.append((exe, cwd))


# ---------------------------------------------------------------------------- install core


def test_install_swaps_in_place_with_progress_shortcut_and_restart(tmp_path: Path) -> None:
    staged = _staged(tmp_path)
    target = _install(tmp_path)
    rec = _Recorder()
    res = ui.run_install(
        _plan(staged, target), rec.progress, shortcut_fn=rec.shortcut, launcher=rec.launch, timestamp="T1"
    )
    assert (target / "COZONE.exe").read_bytes() == b"NEW-EXE"
    assert not (target / "_internal" / "old_only.dat").exists()
    assert (target / "aggregation_sources.json").read_bytes() == b'{"mine": true}'
    assert not list(target.parent.glob("*.rollback-*"))
    assert res.launched and rec.launched == [(target / "COZONE.exe", target)]
    assert rec.shortcuts and rec.shortcuts[0]["exe"] == target / "COZONE.exe" and rec.shortcuts[0]["allow_secondary"]
    steps = [e[0] for e in rec.events]
    for step in ("wait", "backup", "copy", "verify", "shortcut", "launch", "done"):
        assert step in steps, steps
    pcts = [e[1] for e in rec.events]
    assert pcts == sorted(pcts) and pcts[-1] == 100
    copy_msgs = [e[2] for e in rec.events if e[0] == "copy"]
    assert any("13/13" in m for m in copy_msgs), copy_msgs
    assert staged.is_dir(), "the staged copy is the running installer and must stay until the next start"


def test_install_waits_for_old_instance_and_can_time_out(tmp_path: Path) -> None:
    staged = _staged(tmp_path)
    target = _install(tmp_path)
    state = {"n": 0}

    def alive(_pid):
        state["n"] += 1
        return state["n"] < 3

    rec = _Recorder()
    ui.run_install(_plan(staged, target, wait_pid=4242), rec.progress, alive=alive,
                   shortcut_fn=rec.shortcut, launcher=rec.launch)
    assert rec.events[0][2] == "等待旧版本退出…"
    assert (target / "COZONE.exe").read_bytes() == b"NEW-EXE"

    target2 = _install(tmp_path / "second")
    with pytest.raises(InstallError, match="旧版本仍在运行"):
        ui.run_install(_plan(staged, target2, wait_pid=4242), alive=lambda _p: True, wait_timeout=0.3,
                       shortcut_fn=rec.shortcut, launcher=rec.launch)
    assert (target2 / "COZONE.exe").read_bytes() == b"OLD-EXE"


def test_copy_failure_restores_previous_version_untouched(tmp_path: Path) -> None:
    staged = _staged(tmp_path)
    target = _install(tmp_path)
    before = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    calls = {"n": 0}

    def flaky_copy(src, dst):
        calls["n"] += 1
        if calls["n"] == 5:
            raise OSError(28, "No space left on device")
        import shutil

        shutil.copy2(src, dst)

    rec = _Recorder()
    with pytest.raises(InstallError, match="已恢复原版本"):
        ui.run_install(_plan(staged, target), rec.progress, copy_file=flaky_copy, shortcut_fn=rec.shortcut,
                       launcher=rec.launch, retry_delay=0.01)
    after = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}
    assert after == before
    assert not list(target.parent.glob("*.rollback-*"))
    assert rec.launched == [] and rec.shortcuts == []


def test_locked_folder_is_retried_then_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staged = _staged(tmp_path)
    target = _install(tmp_path)
    real_replace = os.replace
    fails = {"n": 2}

    def locked_replace(src, dst):
        if Path(src) == target and fails["n"] > 0:
            fails["n"] -= 1
            raise PermissionError(32, "being used by another process")
        return real_replace(src, dst)

    monkeypatch.setattr(ui.os, "replace", locked_replace)
    rec = _Recorder()
    ui.run_install(_plan(staged, target), rec.progress, retry_delay=0.01, shortcut_fn=rec.shortcut,
                   launcher=rec.launch)
    assert any("等待文件释放" in e[2] for e in rec.events)
    assert (target / "COZONE.exe").read_bytes() == b"NEW-EXE"

    target2 = _install(tmp_path / "locked")
    fails["n"] = 10**6

    def always_locked(src, dst):
        if Path(src) == target2:
            raise PermissionError(32, "being used by another process")
        return real_replace(src, dst)

    monkeypatch.setattr(ui.os, "replace", always_locked)
    with pytest.raises(InstallError):
        ui.run_install(_plan(staged, target2), retry_attempts=3, retry_delay=0.01, shortcut_fn=rec.shortcut,
                       launcher=rec.launch)
    assert (target2 / "COZONE.exe").read_bytes() == b"OLD-EXE"
    assert (target2 / "aggregation_sources.json").read_bytes() == b'{"mine": true}'
    assert (target2 / "_internal" / "old_only.dat").read_bytes() == b"OLD"


def test_unticked_shortcut_is_remembered_for_the_new_version(tmp_path: Path) -> None:
    staged = _staged(tmp_path)
    target = _install(tmp_path)
    rec = _Recorder()
    ui.run_install(_plan(staged, target, create_shortcut=False), shortcut_fn=rec.shortcut, launcher=rec.launch)
    assert rec.shortcuts == []
    assert ds.shortcut_opted_out(target)
    ui.run_install(_plan(_staged(tmp_path / "again"), target, create_shortcut=True), shortcut_fn=rec.shortcut,
                   launcher=rec.launch)
    assert not ds.shortcut_opted_out(target) and len(rec.shortcuts) == 1


def test_standard_mode_installs_new_versioned_folder_and_keeps_custom_sources(tmp_path: Path) -> None:
    staged = _staged(tmp_path)
    old = _install(tmp_path)
    target = tmp_path / "Programs" / "COZONE-v1.0.7" / "COZONE"
    rec = _Recorder()
    ui.run_install(_plan(staged, target, mode="standard", previous_exe=str(old / "COZONE.exe")),
                   shortcut_fn=rec.shortcut, launcher=rec.launch)
    assert (target / "COZONE.exe").read_bytes() == b"NEW-EXE"
    assert (target / "aggregation_sources.json").read_bytes() == b'{"mine": true}'
    assert (old / "COZONE.exe").read_bytes() == b"OLD-EXE"
    assert rec.shortcuts[0]["previous_exe"] == old / "COZONE.exe"


def test_plan_validation_refuses_mismatched_or_nested_paths(tmp_path: Path) -> None:
    staged = _staged(tmp_path)
    target = _install(tmp_path)
    good = _plan(staged, target)
    ui.validate_plan(good)
    with pytest.raises(InstallError):
        ui.validate_plan(_plan(staged, staged))
    with pytest.raises(InstallError):
        ui.validate_plan(_plan(staged, staged / "inner"))
    with pytest.raises(InstallError):
        ui.validate_plan(_plan(tmp_path / "nothing", target))
    with pytest.raises(InstallError):
        ui.validate_plan(_plan(staged, target, version="../1"))
    with pytest.raises(InstallError):
        ui.validate_plan(good, installer_exe=tmp_path / "other" / "COZONE.exe")
    ui.validate_plan(good, installer_exe=staged / "COZONE.exe")
    path = ui.write_plan(good, tmp_path / "staging" / "v1.0.7")
    loaded = ui.load_plan(path)
    assert loaded == good


# ---------------------------------------------------------------------------- application side


def test_prepare_gui_install_writes_plan_for_portable_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OG_EXTERNAL_TEST_PROFILE", raising=False)
    monkeypatch.setenv("COZONE_DESKTOP_DIR", str(tmp_path / "Desktop"))
    staged = _staged(tmp_path)
    target = _install(tmp_path)
    plan_path = app_updater.prepare_gui_install(
        staged, version="1.0.7", current_exe=target / "COZONE.exe", pid=777, create_shortcut=True, theme="paper"
    )
    assert plan_path == tmp_path / "staging" / "v1.0.7" / ui.PLAN_NAME
    plan = ui.load_plan(plan_path)
    assert plan.mode == "portable" and Path(plan.target_dir) == target.resolve()
    assert plan.wait_pid == 777 and plan.create_shortcut and plan.theme == "paper"
    assert plan.desktop_dir == str(tmp_path / "Desktop")
    assert not app_updater.installer_ready(plan_path)
    ui.mark_ready(plan_path)
    assert app_updater.installer_ready(plan_path)


def test_gui_installer_only_for_packaged_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COZONE_GUI_INSTALLER", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert app_updater.use_gui_installer("win32") is False
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert app_updater.use_gui_installer("win32") is True
    assert app_updater.use_gui_installer("darwin") is False
    monkeypatch.setenv("COZONE_GUI_INSTALLER", "0")
    assert app_updater.use_gui_installer("win32") is False


def test_cleanup_staging_leftovers_keeps_running_copy(tmp_path: Path) -> None:
    root = tmp_path / "app_update"
    _touch(root / "v1.0.5" / "COZONE-Setup-win64-v1.0.5.exe", make_minimal_pe_bytes(b"OLD"))
    _touch(root / "v1.0.6" / "extracted" / "COZONE" / "COZONE.exe")
    running = _touch(root / "v1.0.7" / "extracted" / "COZONE" / "COZONE.exe")
    _touch(root / "COZONE-Setup-win64-v1.0.7.exe.part", b"partial")
    _touch(root / "unrelated.txt", b"x")
    removed = app_updater.cleanup_staging_leftovers(root, keep_exe=running)
    assert removed == 3
    assert not (root / "v1.0.5").exists() and not (root / "v1.0.6").exists()
    assert not (root / "COZONE-Setup-win64-v1.0.7.exe.part").exists()
    assert (root / "v1.0.7").exists() and (root / "unrelated.txt").exists()


# ---------------------------------------------------------------------------- installer window & dialog


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _spin(qapp, predicate, timeout: float = 10.0) -> None:
    import time

    end = time.monotonic() + timeout
    while time.monotonic() < end and not predicate():
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()


def test_installer_window_shows_progress_then_restarts(qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cozone.gui import update_installer as gui

    monkeypatch.setattr(gui, "_LAUNCH_DELAY_MS", 10)
    staged = _staged(tmp_path)
    target = _install(tmp_path)
    rec = _Recorder()
    seen: list[int] = []

    def run(plan, progress, **kw):
        res = ui.run_install(plan, lambda s, p, m: (seen.append(p), progress(s, p, m)), shortcut_fn=rec.shortcut,
                             **kw)
        return res

    win = gui.InstallerWindow(_plan(staged, target), run=run, launcher=rec.launch)
    win.show()
    assert win.shortcut_check.isChecked()
    assert str(target) in win.location_label.text()
    _spin(qapp, lambda: rec.launched)
    assert rec.launched == [(target / "COZONE.exe", target)]
    assert win.progress_bar.value() == 100 and "v1.0.7" in win.headline.text()
    assert (target / "COZONE.exe").read_bytes() == b"NEW-EXE"
    assert seen and max(seen) == 100
    assert not win.isVisible()


def test_installer_window_failure_offers_retry_and_old_version(qapp, tmp_path: Path) -> None:
    from cozone.gui import update_installer as gui

    target = _install(tmp_path)
    attempts = {"n": 0}
    rec = _Recorder()

    def run(plan, progress, **kw):
        attempts["n"] += 1
        progress("copy", 40, "正在复制新版本文件（3/10）…")
        if attempts["n"] == 1:
            raise InstallError("磁盘空间不足（已恢复原版本）")
        return ui.InstallResult(target_exe=plan.target_exe, shortcut=None, launched=False)

    win = gui.InstallerWindow(_plan(_staged(tmp_path), target), run=run, launcher=rec.launch)
    win.show()
    _spin(qapp, lambda: win.state == "failed")
    assert win.state == "failed"
    assert "磁盘空间不足" in win.error_label.text() and not win.error_label.isHidden()
    assert not win.btn_retry.isHidden() and not win.btn_open_old.isHidden() and not win.btn_close.isHidden()
    win.btn_retry.click()
    _spin(qapp, lambda: win.state in ("done", "launched"))
    assert attempts["n"] == 2
    win.close()


def test_update_dialog_hands_off_to_setup_exe_and_quits(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cozone.gui.studio import app_update_dialog as dlg_mod

    target = _install(tmp_path)
    info, staged_exe, stage_root, pe_sha = _stage_setup_exe(tmp_path, version="1.0.7", current_version="1.0.6")
    assert app_updater.is_windows_setup(info)
    launched_cmds: list[list[str]] = []
    real_apply = app_updater.apply_staged_update

    def wrapped_apply(staged_path, **kw):
        return real_apply(
            staged_path,
            current_exe=target / "COZONE.exe",
            pid=7777,
            sys_platform="win32",
            launcher=lambda cmd, **_lkw: launched_cmds.append(list(cmd)),
            **kw,
        )

    monkeypatch.setattr(dlg_mod, "apply_staged_update", wrapped_apply)

    try:
        # 1. Default checked shortcut -> /TASKS=desktopicon + /UPDATE auto-restart
        quits_on: list[int] = []
        dlg_on = dlg_mod.AppUpdateDialog(None, None, preloaded_info=info, request_app_quit=lambda: quits_on.append(1))
        try:
            assert dlg_on.shortcut_check.isChecked()
            dlg_on._on_staged(staged_exe)
            _spin(qapp, lambda: quits_on)
            assert quits_on == [1]
            assert dlg_on.progress_bar.value() == 100
        finally:
            dlg_on.done(0)
            dlg_on.deleteLater()
            qapp.processEvents()

        assert launched_cmds
        cmd_on = launched_cmds[-1]
        assert cmd_on[0] == str(staged_exe.resolve())
        for flag in (
            "/CURRENTUSER",
            "/SILENT",
            "/SP-",
            "/NOCANCEL",
            "/CLOSEAPPLICATIONS",
            "/UPDATE",
            "/WAITPID=7777",
            f"/DIR={target.resolve()}",
            "/TASKS=desktopicon",
        ):
            assert flag in cmd_on, cmd_on
        assert "/MERGETASKS=!desktopicon" not in cmd_on

        # 2. Unticked shortcut -> /MERGETASKS=!desktopicon
        quits_off: list[int] = []
        dlg_off = dlg_mod.AppUpdateDialog(None, None, preloaded_info=info, request_app_quit=lambda: quits_off.append(1))
        try:
            dlg_off.shortcut_check.setChecked(False)
            dlg_off._on_staged(staged_exe)
            _spin(qapp, lambda: quits_off)
            assert quits_off == [1]
            assert dlg_off.progress_bar.value() == 100
        finally:
            dlg_off.done(0)
            dlg_off.deleteLater()
            qapp.processEvents()

        cmd_off = launched_cmds[-1]
        assert "/MERGETASKS=!desktopicon" in cmd_off
        assert "/TASKS=desktopicon" not in cmd_off
        assert app_updater._verified_setups.get(str(staged_exe.resolve())) == pe_sha
        # Non-destructive: current install files & custom sources remain intact before Inno Setup replaces them
        assert (target / "COZONE.exe").read_bytes() == b"OLD-EXE"
        assert (target / "aggregation_sources.json").read_bytes() == b'{"mine": true}'
    finally:
        app_updater.cleanup_staging_leftovers(stage_root)


def test_update_dialog_hands_off_to_installer_and_quits_once_window_is_up(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cozone.gui.studio import app_update_dialog as dlg_mod

    staged = _staged(tmp_path)
    plan_path = tmp_path / "staging" / "v1.0.7" / ui.PLAN_NAME
    calls: dict = {}

    class _Proc:
        def poll(self):
            return None

        def kill(self):
            calls["killed"] = True

    def fake_prepare(staged_dir, **kw):
        calls["prepare"] = (staged_dir, kw)
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text("{}", encoding="utf-8")
        return plan_path

    def fake_start(path):
        calls["start"] = path
        ui.mark_ready(path)
        return _Proc()

    info = _setup_release_info("1.0.7", "1.0.6")
    monkeypatch.setattr(dlg_mod, "is_windows_setup", lambda _info: False)
    monkeypatch.setattr(dlg_mod, "use_gui_installer", lambda: True)
    monkeypatch.setattr(dlg_mod, "prepare_gui_install", fake_prepare)
    monkeypatch.setattr(dlg_mod, "start_gui_installer", fake_start)
    monkeypatch.setattr(dlg_mod, "apply_staged_update", lambda *a, **k: calls.setdefault("script", True))
    quits: list[int] = []
    dlg = dlg_mod.AppUpdateDialog(None, None, preloaded_info=info, request_app_quit=lambda: quits.append(1))
    try:
        dlg.shortcut_check.setChecked(False)
        dlg._on_staged(staged)
        _spin(qapp, lambda: quits)
        assert quits == [1]
        assert calls["prepare"][1]["create_shortcut"] is False
        assert "script" not in calls and "killed" not in calls
    finally:
        dlg.done(0)
        dlg.deleteLater()
        qapp.processEvents()


def test_update_dialog_setup_launch_failure_keeps_current_version_and_offers_retry(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cozone.gui.studio import app_update_dialog as dlg_mod

    target = _install(tmp_path)
    info, staged_exe, stage_root, _sha = _stage_setup_exe(tmp_path, version="1.0.7", current_version="1.0.6")
    # Tamper with staged PE after verification -> TOCTOU guard must refuse to launch
    staged_exe.write_bytes(make_minimal_pe_bytes(b"TAMPERED-AFTER-VERIFY" * 32))
    launched: list[list[str]] = []
    real_apply = app_updater.apply_staged_update

    monkeypatch.setattr(
        dlg_mod,
        "apply_staged_update",
        lambda path, **kw: real_apply(
            path,
            current_exe=target / "COZONE.exe",
            pid=7777,
            sys_platform="win32",
            launcher=lambda cmd, **_lkw: launched.append(list(cmd)),
            **kw,
        ),
    )
    quits: list[int] = []
    dlg = dlg_mod.AppUpdateDialog(None, None, preloaded_info=info, request_app_quit=lambda: quits.append(1))
    try:
        dlg._on_staged(staged_exe)
        _spin(qapp, lambda: dlg._last_apply_failed)
        assert dlg._last_apply_failed is True
        assert quits == [] and launched == []
        assert not dlg.error_panel.isHidden()
        assert "SHA-256" in dlg.error_label.text() or "篡改" in dlg.error_label.text()
        assert not dlg.btn_retry.isHidden() and dlg.btn_retry.isEnabled()
        assert (target / "COZONE.exe").read_bytes() == b"OLD-EXE"
        assert (target / "aggregation_sources.json").read_bytes() == b'{"mine": true}'
    finally:
        dlg.done(0)
        dlg.deleteLater()
        qapp.processEvents()
        app_updater.cleanup_staging_leftovers(stage_root)


def test_update_dialog_falls_back_to_helper_script_when_installer_cannot_start(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cozone.gui.studio import app_update_dialog as dlg_mod

    staged = _staged(tmp_path)
    calls: dict = {}

    def broken_prepare(*_a, **_k):
        raise app_updater.AppUpdateError("installer unavailable")

    info = _setup_release_info("1.0.7", "1.0.6")
    # Exercise the non-setup fallback branch (prepare_gui_install failure -> helper script)
    monkeypatch.setattr(dlg_mod, "is_windows_setup", lambda _info: False)
    monkeypatch.setattr(dlg_mod, "use_gui_installer", lambda: True)
    monkeypatch.setattr(dlg_mod, "prepare_gui_install", broken_prepare)
    monkeypatch.setattr(dlg_mod, "apply_staged_update", lambda path, **k: calls.setdefault("script", (path, k)))
    quits: list[int] = []
    dlg = dlg_mod.AppUpdateDialog(None, None, preloaded_info=info, request_app_quit=lambda: quits.append(1))
    try:
        dlg._on_staged(staged)
        assert calls["script"][0] == staged and quits == [1]
    finally:
        dlg.done(0)
        dlg.deleteLater()
        qapp.processEvents()


def test_relaunch_forwards_test_profile_args(qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cozone.gui import update_installer as gui

    monkeypatch.setattr(gui, "_LAUNCH_DELAY_MS", 10)
    staged = _staged(tmp_path)
    target = _install(tmp_path)
    rec = _Recorder()
    launched_with_args: list[tuple[Path, Path, list[str]]] = []

    def launch_with_args(exe: Path, cwd: Path, args: list[str] = ()) -> None:
        launched_with_args.append((exe, cwd, list(args)))

    ui.run_install(
        _plan(staged, target, shortcut_args="--test-profile"),
        shortcut_fn=rec.shortcut,
        launcher=launch_with_args,
    )
    assert launched_with_args == [(target / "COZONE.exe", target, ["--test-profile"])]

    launched_with_args.clear()
    target2 = _install(tmp_path / "win")
    win = gui.InstallerWindow(
        _plan(staged, target2, shortcut_args="--test-profile"),
        run=lambda p, prog, **kw: ui.run_install(p, prog, shortcut_fn=rec.shortcut, **kw),
        launcher=launch_with_args,
    )
    win.show()
    _spin(qapp, lambda: launched_with_args)
    assert launched_with_args == [(target2 / "COZONE.exe", target2, ["--test-profile"])]
    assert not win.isVisible()
