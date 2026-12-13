"""Offline regression suite for COZONE Studio v1.0.9 Windows Setup EXE AppUpdateDialog UX."""
from __future__ import annotations

import ast
import hashlib
import os
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPushButton, QWidget

from cozone.core import app_updater
from cozone.gui import qthreads as QT
from cozone.gui.studio import app_update_dialog
from cozone.gui.studio.app_update_dialog import (
    AppUpdateDialog,
    _contrast_ratio,
    has_installable_asset,
)
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parent.parent
DIALOG_SOURCE = REPO_ROOT / "cozone" / "gui" / "studio" / "app_update_dialog.py"
_RELEASE_BASE = "https://github.com/bwins0668/COZONE-Studio/releases/download"
_ZIP_WORDING_RE = re.compile(r"(?:\.zip\b|\bzip\b|解压)", re.IGNORECASE)


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


def _fake_host() -> SimpleNamespace:
    return SimpleNamespace(s=SimpleNamespace(proxy_for=lambda _n: "", proxy=""))


def _make_exe_info(
    *,
    version: str = "1.0.9",
    current_version: str = "1.0.8",
    asset_size: int = 148_000_000,
    include_sha256: bool = True,
    update_available: bool | None = None,
    expected_sha256: str = "",
    asset_name: str | None = None,
) -> app_updater.AppReleaseInfo:
    tag = f"v{version}"
    full_name = asset_name if asset_name is not None else f"COZONE-Setup-win64-{tag}.exe"
    if update_available is None:
        update_available = app_updater.is_newer_version(version, current_version)
    return app_updater.AppReleaseInfo(
        version=version,
        tag_name=tag,
        html_url=f"https://github.com/bwins0668/COZONE-Studio/releases/tag/{tag}",
        body="",
        published_at="2026-12-13T00:00:00Z",
        full_asset_url=f"{_RELEASE_BASE}/{tag}/{full_name}" if full_name else "",
        full_asset_name=full_name,
        full_asset_size=asset_size,
        lite_asset_url="",
        lite_asset_name="",
        lite_asset_size=0,
        sha256_url=f"{_RELEASE_BASE}/{tag}/SHA256SUMS-win64.txt" if include_sha256 else "",
        update_available=update_available,
        current_version=current_version,
        current_variant="full",
        expected_sha256=expected_sha256,
    )


def _spin(qapp: QApplication, predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not predicate():
        qapp.processEvents()
        time.sleep(0.01)
    qapp.processEvents()
    return bool(predicate())


def _cleanup_dialog(qapp: QApplication, dlg: AppUpdateDialog) -> None:
    dlg.close()
    dlg.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()
    assert QT.wait_orphans(5000) is True


# ====================================================================== 1. Copy-guard, tooltips & privacy


def test_all_tooltips_within_20_chars_and_copy_guard_clean(qapp: QApplication) -> None:
    from tests import test_v088_ui_polish as ui_polish
    from tests import test_v091_copy_guard as copy_guard

    raw = DIALOG_SOURCE.read_bytes()
    assert b"\r\n" not in raw, "app_update_dialog.py must use pure LF line endings"
    source_text = raw.decode("utf-8")
    tree = ast.parse(source_text)

    assert copy_guard.tooltip_violations("studio/app_update_dialog.py", tree) == []
    assert copy_guard.hype_violations("studio/app_update_dialog.py", tree) == []
    assert copy_guard.brand_violations("studio/app_update_dialog.py", tree) == []
    assert copy_guard.name_violations("cozone/gui/studio/app_update_dialog.py", source_text) == []
    assert ui_polish.FORBIDDEN_DISCLOSURE_RE.findall(source_text) == []
    assert _ZIP_WORDING_RE.findall(source_text) == []

    info = _make_exe_info(expected_sha256="a1b2c3d4" * 8)
    dlg = AppUpdateDialog(_fake_host(), preloaded_info=info)
    try:
        dlg.show()
        qapp.processEvents()

        assert dlg.btn_install.toolTip() == "下载校验后自动安装并重启"
        checked_tips: list[tuple[str, str]] = []
        for widget in dlg.findChildren(QWidget):
            tip = str(widget.toolTip() or "")
            if tip:
                compact = re.sub(r"\s+", "", tip)
                assert len(compact) <= 20, f"tooltip > 20 chars on {widget}: {tip!r}"
                checked_tips.append((type(widget).__name__, tip))
            for attr in ("text", "toolTip", "accessibleName", "windowTitle"):
                fn = getattr(widget, attr, None)
                if callable(fn):
                    val = str(fn() or "")
                    assert not ui_polish.FORBIDDEN_DISCLOSURE_RE.search(val), f"disclosure leak: {val!r}"
                    assert not _ZIP_WORDING_RE.search(val), f"unexpected zip wording: {val!r}"
        assert len(checked_tips) >= 6
    finally:
        _cleanup_dialog(qapp, dlg)


# ====================================================================== 2. Windows EXE release info & default shortcut


def test_renders_windows_setup_exe_release_info_and_default_shortcut(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_dir = tmp_path / "Programs" / "COZONE"
    plan_calls: list[tuple[str, dict]] = []

    def fake_plan(version: str, **kwargs):
        plan_calls.append((version, kwargs))
        return {
            "mode": "setup",
            "target_dir": str(target_dir),
            "target_exe": str(target_dir / "COZONE.exe"),
        }

    monkeypatch.setattr(app_update_dialog, "planned_update_target", fake_plan)
    sample_sha = "0123456789abcdef" * 4
    info = _make_exe_info(
        version="1.0.9",
        current_version="1.0.8",
        asset_size=148_000_000,
        expected_sha256=sample_sha,
    )
    assert has_installable_asset(info) is True

    dlg = AppUpdateDialog(_fake_host(), preloaded_info=info)
    try:
        dlg.show()
        qapp.processEvents()

        assert dlg.headline_label.text() == "发布了 v1.0.9"
        assert "v1.0.8" in dlg.current_label.text()
        assert "v1.0.9" in dlg.target_label.text()
        assert dlg.latest_badge.text() == "发现新版本"
        assert sample_sha in dlg.sha256_label.text()

        status_text = dlg.status_label.text()
        assert "Windows 安装程序" in status_text
        assert "进度" in status_text
        assert "自动重启" in status_text
        assert not _ZIP_WORDING_RE.search(status_text)

        assert plan_calls and plan_calls[-1] == ("1.0.9", {"setup": True})
        assert dlg.location_label.isVisible() is True
        loc_text = dlg.location_label.text()
        assert str(target_dir) in loc_text
        assert "更新后位置" in loc_text
        assert "安装窗口" in loc_text
        assert "更新进度" in loc_text
        assert "自动重启" in loc_text
        assert not _ZIP_WORDING_RE.search(loc_text)

        assert dlg.shortcut_check.isChecked() is True
        if sys.platform == "win32":
            assert dlg.shortcut_check.isVisible() is True
            assert dlg.shortcut_check.isEnabled() is True

        assert dlg.btn_install.isVisible() is True
        assert dlg.btn_install.isEnabled() is True
        assert dlg.btn_install.text() == "一键更新"
        assert dlg.btn_close.text() == "稍后"
        assert dlg.btn_retry.isVisible() is False
        assert dlg.btn_cancel.isVisible() is False
        assert dlg.progress_bar.isVisible() is False
        assert dlg.error_panel.isVisible() is False
        assert dlg.variant_row_widget.isVisible() is False
        assert dlg.notes_view.isVisible() is False
    finally:
        _cleanup_dialog(qapp, dlg)


def test_rejects_zip_or_missing_sha256_on_windows_and_handles_up_to_date(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_update_dialog.sys, "platform", "win32")

    # 1) Legacy .zip asset on Windows must NOT be installable
    zip_info = _make_exe_info(
        version="1.0.9",
        current_version="1.0.8",
        asset_name="COZONE-win64-v1.0.9.zip",
    )
    assert has_installable_asset(zip_info) is False
    dlg = AppUpdateDialog(_fake_host(), preloaded_info=zip_info)
    try:
        dlg.show()
        qapp.processEvents()
        assert dlg.latest_badge.text() == "暂不可安装"
        assert dlg.btn_install.isVisible() is False
        assert dlg.btn_install.isEnabled() is False
        assert dlg.shortcut_check.isVisible() is False
        assert dlg.location_label.isVisible() is False
        for lbl in dlg.findChildren(QLabel):
            assert not _ZIP_WORDING_RE.search(lbl.text())

        # 2) Valid .exe asset missing SHA256SUMS manifest must NOT be installable
        no_sha = _make_exe_info(version="1.0.9", current_version="1.0.8", include_sha256=False)
        assert has_installable_asset(no_sha) is False
        dlg._apply_release_info(no_sha)
        qapp.processEvents()
        assert dlg.latest_badge.text() == "暂不可安装"
        assert "缺少校验清单" in dlg.sha256_label.text()
        assert "SHA-256" in dlg.status_label.text()
        assert dlg.btn_install.isVisible() is False
        assert dlg.btn_install.isEnabled() is False
        assert dlg.shortcut_check.isVisible() is False

        # 3) Up-to-date release hides install controls & shortcut checkbox
        up_to_date = _make_exe_info(version="1.0.9", current_version="1.0.9", update_available=False)
        dlg._apply_release_info(up_to_date)
        qapp.processEvents()
        assert dlg.latest_badge.text() == "已是最新"
        assert "v1.0.9" in dlg.headline_label.text()
        assert dlg.btn_install.isVisible() is False
        assert dlg.btn_install.isEnabled() is False
        assert dlg.shortcut_check.isVisible() is False
        assert dlg.location_label.isVisible() is False
        assert dlg.btn_close.text() == "关闭"
    finally:
        _cleanup_dialog(qapp, dlg)


# ====================================================================== 3. Progress & cancel worker cleanup


def test_progress_updates_and_immediate_cancel_cleans_part(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage_root = tmp_path / "cancel_stage"
    part_ready = threading.Event()
    progress_sent = threading.Event()
    sample_sha = "f0e1d2c3b4a59687" * 4

    def slow_download(rel_info, **kw):
        s_dir = Path(kw["staging_root"]) / f"v{rel_info.version}"
        s_dir.mkdir(parents=True, exist_ok=True)
        part = s_dir / f"{rel_info.full_asset_name}.part"
        part.write_bytes(b"PARTIAL-EXE-DATA")
        sha_cb = kw.get("sha256_cb")
        if callable(sha_cb):
            sha_cb(sample_sha)
        prog_cb = kw.get("progress_cb")
        if callable(prog_cb):
            prog_cb(42, f"正在下载 {rel_info.full_asset_name}…", 42 * 1024 * 1024, 100 * 1024 * 1024)
        part_ready.set()
        progress_sent.set()
        cancel_check = kw.get("cancel_check")
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            if callable(cancel_check) and cancel_check():
                raise app_updater.AppUpdateError("已取消更新")
            time.sleep(0.01)
        raise app_updater.AppUpdateError("已取消更新")

    monkeypatch.setattr(app_update_dialog, "download_and_stage_release", slow_download)
    info = _make_exe_info(version="1.0.9", current_version="1.0.8", asset_size=100 * 1024 * 1024)

    # A) Explicit cancel button click stops worker immediately & cleans .part
    dlg = AppUpdateDialog(_fake_host(), preloaded_info=info, staging_root=stage_root)
    try:
        dlg.show()
        qapp.processEvents()
        dlg.btn_install.click()
        assert part_ready.wait(2.0) and progress_sent.wait(2.0)
        assert _spin(qapp, lambda: dlg.progress_bar.value() == 42)
        assert dlg.progress_bar.isVisible() is True
        assert dlg.btn_cancel.isVisible() is True
        assert dlg.btn_cancel.isEnabled() is True
        assert dlg.shortcut_check.isEnabled() is False
        assert "42%" in dlg.status_label.text()
        assert "42.0 MB" in dlg.status_label.text()
        assert sample_sha in dlg.sha256_label.text()

        dlg.btn_cancel.click()
        qapp.processEvents()
        assert dlg._cancel_event.is_set() is True
        assert dlg._worker is None
        assert dlg.latest_badge.text() == "已取消"
        assert dlg.btn_retry.isVisible() is True
        assert dlg.btn_retry.isEnabled() is True
        assert dlg.btn_cancel.isVisible() is False
        assert dlg.shortcut_check.isEnabled() is True
        assert QT.wait_orphans(5000) is True
        assert list(stage_root.rglob("*.part")) == []
    finally:
        _cleanup_dialog(qapp, dlg)

    # B) Closing the dialog mid-download stops worker & cleans .part
    part_ready.clear()
    progress_sent.clear()
    close_root = tmp_path / "close_stage"
    dlg_close = AppUpdateDialog(_fake_host(), preloaded_info=info, staging_root=close_root)
    try:
        dlg_close.show()
        dlg_close.start_install()
        assert part_ready.wait(2.0)
        assert dlg_close._applying() is True
        dlg_close.close()
        qapp.processEvents()
        assert dlg_close._cancel_event.is_set() is True
        assert dlg_close._worker is None
        assert dlg_close.isVisible() is False
        assert QT.wait_orphans(5000) is True
        assert list(close_root.rglob("*.part")) == []
    finally:
        _cleanup_dialog(qapp, dlg_close)


# ====================================================================== 4. Installer handoff (create_shortcut True/False)


@pytest.mark.parametrize("create_shortcut", [True, False])
def test_exe_setup_handoff_passes_create_shortcut_and_quits(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    create_shortcut: bool,
) -> None:
    stage_root = tmp_path / f"handoff_{create_shortcut}"
    staged_exe = stage_root / "v1.0.9" / "COZONE-Setup-win64-v1.0.9.exe"
    entered_handoff = threading.Event()
    allow_handoff_finish = threading.Event()
    applied_calls: list[tuple[Path, str, bool]] = []
    quit_calls: list[int] = []

    def mock_download(rel_info, **kw):
        staged_exe.parent.mkdir(parents=True, exist_ok=True)
        staged_exe.write_bytes(b"MZ" + b"\x00" * 62 + b"PE\x00\x00")
        prog_cb = kw.get("progress_cb")
        if callable(prog_cb):
            prog_cb(100, "下载与校验完成", 1024, 1024)
        return staged_exe

    def mock_apply(installer: Path, *, version: str, create_shortcut: bool = True, **_kw):
        entered_handoff.set()
        allow_handoff_finish.wait(2.0)
        applied_calls.append((Path(installer), version, bool(create_shortcut)))
        return {"mode": "setup", "launched": True}

    monkeypatch.setattr(app_update_dialog, "download_and_stage_release", mock_download)
    monkeypatch.setattr(app_update_dialog, "apply_staged_update", mock_apply)

    info = _make_exe_info(version="1.0.9", current_version="1.0.8", asset_size=1024)
    dlg = AppUpdateDialog(
        _fake_host(),
        preloaded_info=info,
        request_app_quit=lambda: quit_calls.append(1),
        staging_root=stage_root,
    )
    try:
        dlg.show()
        qapp.processEvents()
        assert dlg.shortcut_check.isChecked() is True
        dlg.shortcut_check.setChecked(create_shortcut)

        dlg.btn_install.click()
        assert _spin(qapp, entered_handoff.is_set)

        # Mid-handoff guards: close & cancel must be blocked while launching Inno Setup
        assert dlg._worker_mode == "handoff"
        assert dlg.btn_close.isEnabled() is False
        assert dlg.btn_cancel.isVisible() is False
        assert dlg.shortcut_check.isEnabled() is False
        assert dlg.progress_bar.isVisible() is True
        dlg.close()
        dlg.done(0)
        qapp.processEvents()
        assert dlg._closed is False

        allow_handoff_finish.set()
        assert _spin(qapp, lambda: len(quit_calls) == 1)
        assert applied_calls == [(staged_exe, "1.0.9", create_shortcut)]
        assert dlg.progress_bar.value() == 100
        assert dlg.result() == QDialog.Accepted
    finally:
        allow_handoff_finish.set()
        _cleanup_dialog(qapp, dlg)


# ====================================================================== 5. Error diagnostics & retry states


def test_error_diagnostics_and_retry_for_check_download_and_launch_failures(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A) Check failure shows error diagnostics without crashing
    monkeypatch.setattr(
        app_update_dialog,
        "check_latest_release",
        lambda **_kw: (_ for _ in ()).throw(app_updater.AppUpdateError("GitHub API 暂时不可达")),
    )
    dlg_chk = AppUpdateDialog(_fake_host(), preloaded_info=None, staging_root=tmp_path / "chk_err")
    try:
        dlg_chk.show()
        assert _spin(qapp, lambda: not dlg_chk._running())
        assert dlg_chk.latest_badge.text() == "检查失败"
        assert dlg_chk.error_panel.isVisible() is True
        assert "GitHub API" in dlg_chk.error_label.text()
        assert dlg_chk.btn_check.isEnabled() is True
    finally:
        _cleanup_dialog(qapp, dlg_chk)

    # B) Download failure -> retry -> launch exception -> retry -> launch False -> retry -> success
    stage_root = tmp_path / "retry_flow"
    staged_exe = stage_root / "v1.0.9" / "COZONE-Setup-win64-v1.0.9.exe"
    dl_attempts = [0]
    apply_attempts = [0]
    quits: list[int] = []

    def flaky_download(rel_info, **kw):
        dl_attempts[0] += 1
        s_dir = Path(kw["staging_root"]) / f"v{rel_info.version}"
        s_dir.mkdir(parents=True, exist_ok=True)
        part = s_dir / f"{rel_info.full_asset_name}.part"
        part.write_bytes(b"TMP")
        if dl_attempts[0] == 1:
            raise app_updater.AppUpdateError("SHA-256 校验失败: 期望 1111…，实际 2222…")
        part.unlink(missing_ok=True)
        staged_exe.write_bytes(b"MZ" + b"\x00" * 62 + b"PE\x00\x00")
        return staged_exe

    def flaky_apply(installer: Path, *, version: str, create_shortcut: bool = True, **_kw):
        apply_attempts[0] += 1
        if apply_attempts[0] == 1:
            raise app_updater.AppUpdateError("安装程序完整性复核失败")
        if apply_attempts[0] == 2:
            return {"mode": "setup", "launched": False}
        return {"mode": "setup", "launched": True}

    monkeypatch.setattr(app_update_dialog, "download_and_stage_release", flaky_download)
    monkeypatch.setattr(app_update_dialog, "apply_staged_update", flaky_apply)

    info = _make_exe_info(version="1.0.9", current_version="1.0.8", asset_size=4096)
    dlg = AppUpdateDialog(
        _fake_host(),
        preloaded_info=info,
        request_app_quit=lambda: quits.append(1),
        staging_root=stage_root,
    )
    try:
        dlg.show()
        qapp.processEvents()

        # Attempt 1: download SHA-256 failure
        dlg.btn_install.click()
        assert _spin(qapp, lambda: not dlg._running() and dlg.error_panel.isVisible())
        assert dl_attempts[0] == 1
        assert dlg.latest_badge.text() == "更新失败"
        assert "SHA-256" in dlg.error_label.text()
        assert dlg.btn_retry.isVisible() is True and dlg.btn_retry.isEnabled() is True
        assert list(stage_root.rglob("*.part")) == []
        assert quits == []

        # Attempt 2: retry download succeeds, launch raises AppUpdateError
        dlg.btn_retry.click()
        assert _spin(qapp, lambda: apply_attempts[0] == 1 and not dlg._running())
        assert dlg.latest_badge.text() == "启动失败"
        assert dlg.error_panel.isVisible() is True
        assert dlg.error_title_label.text() == "启动安装程序失败"
        assert "完整性复核失败" in dlg.error_label.text()
        assert dlg.btn_retry.isVisible() is True and dlg.btn_retry.isEnabled() is True
        assert dlg.btn_close.isEnabled() is True
        assert quits == []

        # Attempt 3: retry launch returns {"launched": False}
        dlg.btn_retry.click()
        assert _spin(qapp, lambda: apply_attempts[0] == 2 and not dlg._running())
        assert dlg.latest_badge.text() == "启动失败"
        assert "未收到安装程序的启动确认" in dlg.error_label.text()
        assert dlg.btn_retry.isVisible() is True and dlg.btn_retry.isEnabled() is True
        assert quits == []

        # Attempt 4: retry succeeds cleanly and triggers app quit
        dlg.btn_retry.click()
        assert _spin(qapp, lambda: len(quits) == 1)
        assert dl_attempts[0] == 4
        assert apply_attempts[0] == 3
        assert dlg.result() == QDialog.Accepted
    finally:
        _cleanup_dialog(qapp, dlg)


# ====================================================================== 6. 4-theme styling & WCAG contrast


def test_four_themes_apply_cleanly_with_wcag_contrast(qapp: QApplication) -> None:
    orig_theme = studio_theme.name
    info = _make_exe_info(expected_sha256="abcdef0123456789" * 4)
    dlg = AppUpdateDialog(_fake_host(), preloaded_info=info)
    try:
        dlg.show()
        dlg._set_error_diagnostics("错误诊断", "示例错误用于验证对比度")
        qapp.processEvents()

        assert tuple(STUDIO_THEMES) == ("obsidian", "midnight", "alabaster", "paper")
        assert callable(getattr(dlg, "apply_theme", None))
        assert callable(getattr(dlg, "_unbind_theme", None))

        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            assert dlg._applied_theme == theme_name

            c = dlg.theme_palette_tokens()
            assert c["theme"] == theme_name
            assert _contrast_ratio(c["text"], c["card"]) >= 4.5, f"{theme_name} text/card"
            assert _contrast_ratio(c["muted"], c["card"]) >= 4.5, f"{theme_name} muted/card"
            assert _contrast_ratio(c["text"], c["bg"]) >= 4.5, f"{theme_name} text/bg"
            assert _contrast_ratio(c["muted"], c["bg"]) >= 4.5, f"{theme_name} muted/bg"
            assert _contrast_ratio(c["sha_fg"], c["sha_bg"]) >= 4.5, f"{theme_name} sha"
            assert _contrast_ratio(c["err_fg"], c["err_bg"]) >= 4.5, f"{theme_name} err"
            assert not dlg.btn_install.icon().isNull()
            assert not dlg.btn_retry.icon().isNull()
            assert not dlg.btn_check.icon().isNull()
            assert not dlg.btn_cancel.icon().isNull()
    finally:
        _cleanup_dialog(qapp, dlg)
        studio_theme.apply(orig_theme, app=qapp)
        qapp.processEvents()


# ====================================================================== 7. Real core end-to-end integration


@pytest.mark.parametrize("create_shortcut", [True, False])
def test_real_core_end_to_end_stage_and_inno_setup_handoff(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    create_shortcut: bool,
) -> None:
    fake_local = tmp_path / "LocalAppData"
    monkeypatch.delenv("OG_EXTERNAL_TEST_PROFILE", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setattr(sys, "frozen", False, raising=False)

    pe_bytes = app_updater.make_minimal_pe_bytes(b"COZONE-SETUP-INTEGRATION-109")
    pe_sha = hashlib.sha256(pe_bytes).hexdigest()
    asset_name = "COZONE-Setup-win64-v1.0.9.exe"
    sums_bytes = f"{pe_sha}  {asset_name}\n".encode("utf-8")

    info = app_updater._build_release_info(
        tag_name="v1.0.9",
        html_url="https://github.com/bwins0668/COZONE-Studio/releases/tag/v1.0.9",
        body="",
        published_at="2026-12-13T00:00:00Z",
        assets=[
            {
                "name": asset_name,
                "size": len(pe_bytes),
                "browser_download_url": f"{_RELEASE_BASE}/v1.0.9/{asset_name}",
                "digest": f"sha256:{pe_sha}",
            },
            {
                "name": "SHA256SUMS-win64.txt",
                "size": len(sums_bytes),
                "browser_download_url": f"{_RELEASE_BASE}/v1.0.9/SHA256SUMS-win64.txt",
            },
        ],
        current_version="1.0.8",
        current_variant="full",
        sys_platform="win32",
        machine="AMD64",
    )

    def offline_fetcher(url: str, **_kw):
        body = sums_bytes if url.endswith("SHA256SUMS-win64.txt") else pe_bytes
        return SimpleNamespace(
            status_code=200,
            content=body,
            headers={"Content-Length": str(len(body))},
            url=url,
        )

    real_download = app_updater.download_and_stage_release
    monkeypatch.setattr(
        app_update_dialog,
        "download_and_stage_release",
        lambda rel, **kw: real_download(rel, fetcher=offline_fetcher, sys_platform="win32", **kw),
    )

    spawned: list[tuple[list[str], dict]] = []

    def fake_popen(cmd, **kw):
        spawned.append((list(cmd), dict(kw)))
        return SimpleNamespace(pid=43210, poll=lambda: None)

    monkeypatch.setattr(app_updater.subprocess, "Popen", fake_popen)

    stage_root = tmp_path / f"real_e2e_{create_shortcut}"
    quits: list[int] = []
    expected_dir = fake_local / "Programs" / "COZONE"

    dlg = AppUpdateDialog(
        _fake_host(),
        preloaded_info=info,
        request_app_quit=lambda: quits.append(1),
        staging_root=stage_root,
    )
    try:
        dlg.show()
        qapp.processEvents()

        assert str(expected_dir) in dlg.location_label.text()
        assert pe_sha in dlg.sha256_label.text()
        assert dlg.shortcut_check.isChecked() is True
        dlg.shortcut_check.setChecked(create_shortcut)

        dlg.btn_install.click()
        assert _spin(qapp, lambda: len(quits) == 1)

        assert len(spawned) == 1
        cmd, _kw = spawned[0]
        staged_exe = (stage_root / "v1.0.9" / asset_name).resolve()
        assert Path(cmd[0]).resolve() == staged_exe
        for flag in (
            "/CURRENTUSER",
            "/SILENT",
            "/SP-",
            "/NOCANCEL",
            "/CLOSEAPPLICATIONS",
            "/UPDATE",
            f"/WAITPID={os.getpid()}",
            f"/DIR={expected_dir}",
        ):
            assert flag in cmd, f"missing flag {flag!r} in {cmd!r}"
        expected_task = "/TASKS=desktopicon" if create_shortcut else "/MERGETASKS=!desktopicon"
        assert expected_task in cmd
        assert dlg.result() == QDialog.Accepted
    finally:
        _cleanup_dialog(qapp, dlg)


def test_real_core_toctou_tamper_blocks_launch_and_surfaces_retry(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_local = tmp_path / "LocalAppData"
    monkeypatch.delenv("OG_EXTERNAL_TEST_PROFILE", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setattr(sys, "frozen", False, raising=False)

    pe_bytes = app_updater.make_minimal_pe_bytes(b"ORIGINAL-CLEAN-SETUP")
    pe_sha = hashlib.sha256(pe_bytes).hexdigest()
    asset_name = "COZONE-Setup-win64-v1.0.9.exe"
    sums_bytes = f"{pe_sha}  {asset_name}\n".encode("utf-8")

    info = _make_exe_info(version="1.0.9", current_version="1.0.8", asset_size=len(pe_bytes))

    def offline_fetcher(url: str, **_kw):
        body = sums_bytes if url.endswith("SHA256SUMS-win64.txt") else pe_bytes
        return SimpleNamespace(
            status_code=200,
            content=body,
            headers={"Content-Length": str(len(body))},
            url=url,
        )

    stage_root = tmp_path / "toctou_stage"
    staged_exe = app_updater.download_and_stage_release(
        info,
        staging_root=stage_root,
        fetcher=offline_fetcher,
        sys_platform="win32",
    )
    # Tamper with staged EXE after verification to trigger TOCTOU rejection in real apply_staged_update
    staged_exe.write_bytes(app_updater.make_minimal_pe_bytes(b"TAMPERED-EVIL-PAYLOAD"))

    spawned: list[list[str]] = []
    monkeypatch.setattr(app_updater.subprocess, "Popen", lambda cmd, **kw: spawned.append(list(cmd)))

    quits: list[int] = []
    dlg = AppUpdateDialog(
        _fake_host(),
        preloaded_info=info,
        request_app_quit=lambda: quits.append(1),
        staging_root=stage_root,
    )
    try:
        dlg.show()
        qapp.processEvents()
        dlg._on_staged(staged_exe)
        assert _spin(qapp, lambda: not dlg._running() and dlg.error_panel.isVisible())

        assert spawned == []
        assert quits == []
        assert dlg.latest_badge.text() == "启动失败"
        assert dlg.error_title_label.text() == "启动安装程序失败"
        assert "SHA-256" in dlg.error_label.text() or "篡改" in dlg.error_label.text()
        assert dlg.btn_retry.isVisible() is True
        assert dlg.btn_retry.isEnabled() is True
    finally:
        _cleanup_dialog(qapp, dlg)
