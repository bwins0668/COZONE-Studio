"""Offline regression suite for COZONE v1.0.2 one-click updater and Full-only builds.

Covers:
1. Public GitHub release repository endpoints (bwins0668/COZONE-Studio).
2. Full-only Windows Setup EXE default and automatic Lite -> Full fallback in download_and_stage_release.
3. Always-visible left-rail app_update_btn in collapsed/expanded modes above accounts and control.
4. Startup background update check auto-popup (non-blocking 1-click prompt) and same-version dedup.
5. Full-only ZIP-free Setup EXE build script contracts and UTF-8 BOM preservation across all PowerShell scripts.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication

REPO_ROOT = Path(__file__).resolve().parent.parent
_SCHEME = "https"
_GH_HOST = "github" + ".com"
_API_HOST = "api." + _GH_HOST
_PUBLIC_REPO = "bwins0668/COZONE-Studio"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _gh_url(path: str) -> str:
    return f"{_SCHEME}://{_GH_HOST}{path}"


def _api_url(path: str) -> str:
    return f"{_SCHEME}://{_API_HOST}{path}"


def _make_release_info(
    *,
    version: str = "1.0.3",
    current_version: str = "1.0.2",
    current_variant: str = "full",
    update_available: bool = True,
    include_lite: bool = False,
    full_size: int = 128_000_000,
):
    from cozone.core.app_updater import AppReleaseInfo

    tag = f"v{version}"
    full_name = f"COZONE-Setup-win64-{tag}.exe"
    lite_name = f"COZONE-win64-lite-{tag}.zip" if include_lite else ""
    return AppReleaseInfo(
        version=version,
        tag_name=tag,
        html_url=_gh_url(f"/{_PUBLIC_REPO}/releases/tag/{tag}"),
        body="",
        published_at="2026-12-12T00:00:00Z",
        full_asset_url=_gh_url(f"/{_PUBLIC_REPO}/releases/download/{tag}/{full_name}"),
        full_asset_name=full_name,
        full_asset_size=full_size,
        lite_asset_url=_gh_url(f"/{_PUBLIC_REPO}/releases/download/{tag}/{lite_name}") if include_lite else "",
        lite_asset_name=lite_name,
        lite_asset_size=64_000_000 if include_lite else 0,
        sha256_url=_gh_url(f"/{_PUBLIC_REPO}/releases/download/{tag}/SHA256SUMS-win64.txt"),
        update_available=update_available,
        current_version=current_version,
        current_variant=current_variant,
    )


def _create_isolated_window(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    monkeypatch.setenv("OG_SKIP_ONBOARDING", "1")
    monkeypatch.setenv("OG_INTENT_PROBE", "0")
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])

    from cozone.core import settings as S
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    s = S.Settings(out_dir=str(tmp_path / "dl"))
    s.check_updates = False

    win = StudioWindow(s)
    if win.page_cinema is not None and hasattr(win.page_cinema, "_init_load_timer"):
        win.page_cinema._init_load_timer.stop()
    return win


# ---------------------------------------------------------------------------
# 1. Public release repository constants
# ---------------------------------------------------------------------------

def test_app_updater_targets_public_cozone_studio_repo() -> None:
    from cozone.core import app_updater

    assert app_updater.GITHUB_REPO == _PUBLIC_REPO
    assert app_updater.RELEASES_API_URL == _api_url(f"/repos/{_PUBLIC_REPO}/releases/latest")
    assert app_updater.RELEASES_WEB_URL == _gh_url(f"/{_PUBLIC_REPO}/releases/latest")


# ---------------------------------------------------------------------------
# 2. Full-only Windows Setup EXE default and Lite -> Full automatic fallback
# ---------------------------------------------------------------------------

def test_download_and_stage_release_defaults_to_full_and_falls_back_from_lite(tmp_path: Path) -> None:
    from cozone.core import app_updater

    setup_bytes = app_updater.make_minimal_pe_bytes(b"COZONE-FULL-SETUP-PAYLOAD")
    setup_sha = hashlib.sha256(setup_bytes).hexdigest()
    sha256_manifest = f"{setup_sha}  COZONE-Setup-win64-v1.0.3.exe\n".encode("utf-8")

    def _resp(url: str):
        payload = sha256_manifest if url.endswith("SHA256SUMS-win64.txt") else setup_bytes
        return SimpleNamespace(
            status_code=200,
            content=payload,
            headers={"Content-Length": str(len(payload))},
            url=url,
        )

    # Case A: variant=None defaults to Full Setup EXE even when current_variant="lite" and a legacy lite URL exists
    info_both = _make_release_info(
        version="1.0.3",
        current_version="1.0.2",
        current_variant="lite",
        include_lite=True,
        full_size=len(setup_bytes),
    )
    requested_default: list[str] = []

    def fetch_default(url: str, **_kw):
        requested_default.append(url)
        return _resp(url)

    staged_default = app_updater.download_and_stage_release(
        info_both,
        variant=None,
        staging_root=tmp_path / "stage_default",
        fetcher=fetch_default,
        run_selfcheck=False,
        sys_platform="win32",
    )
    assert set(requested_default) == {info_both.sha256_url, info_both.full_asset_url}
    assert staged_default.is_file()
    assert staged_default.name == "COZONE-Setup-win64-v1.0.3.exe"
    assert hashlib.sha256(staged_default.read_bytes()).hexdigest() == setup_sha

    # Case B: current_variant="lite" with lite_asset_url="" seamlessly falls back to Full Setup EXE
    info_full_only = _make_release_info(
        version="1.0.3",
        current_version="1.0.2",
        current_variant="lite",
        include_lite=False,
        full_size=len(setup_bytes),
    )
    assert info_full_only.lite_asset_url == ""

    requested_fallback: list[str] = []

    def fetch_fallback(url: str, **_kw):
        requested_fallback.append(url)
        return _resp(url)

    staged_fallback = app_updater.download_and_stage_release(
        info_full_only,
        variant="lite",
        staging_root=tmp_path / "stage_fallback_explicit",
        fetcher=fetch_fallback,
        run_selfcheck=False,
        sys_platform="win32",
    )
    assert set(requested_fallback) == {info_full_only.sha256_url, info_full_only.full_asset_url}
    assert staged_fallback.is_file()
    assert staged_fallback.name == "COZONE-Setup-win64-v1.0.3.exe"
    assert hashlib.sha256(staged_fallback.read_bytes()).hexdigest() == setup_sha

    requested_none: list[str] = []

    def fetch_none(url: str, **_kw):
        requested_none.append(url)
        return _resp(url)

    staged_none = app_updater.download_and_stage_release(
        info_full_only,
        variant=None,
        staging_root=tmp_path / "stage_fallback_none",
        fetcher=fetch_none,
        run_selfcheck=False,
        sys_platform="win32",
    )
    assert set(requested_none) == {info_full_only.sha256_url, info_full_only.full_asset_url}
    assert staged_none.is_file()
    assert staged_none.name == "COZONE-Setup-win64-v1.0.3.exe"

    # Case C: Legacy Windows .zip release asset is strictly rejected
    legacy_zip_info = app_updater.AppReleaseInfo(
        **{
            **info_full_only.__dict__,
            "full_asset_name": "COZONE-win64-v1.0.3.zip",
            "full_asset_url": _gh_url(f"/{_PUBLIC_REPO}/releases/download/v1.0.3/COZONE-win64-v1.0.3.zip"),
        }
    )
    with pytest.raises(app_updater.AppUpdateError):
        app_updater.download_and_stage_release(
            legacy_zip_info,
            variant="full",
            staging_root=tmp_path / "stage_legacy_zip",
            fetcher=fetch_none,
            run_selfcheck=False,
            sys_platform="win32",
        )


# ---------------------------------------------------------------------------
# 3. Always-visible left-rail button (collapsed + expanded) & ordering
# ---------------------------------------------------------------------------

def test_left_rail_update_button_always_visible_and_ordered_above_accounts_and_settings(
    qapp, tmp_path: Path, monkeypatch
) -> None:
    win = _create_isolated_window(tmp_path, monkeypatch)
    try:
        win.resize(1260, 830)
        win.show()
        qapp.processEvents()

        # Collapsed mode: always visible with short label "更新"
        win._set_rail_collapsed(True)
        qapp.processEvents()
        assert win.app_update_btn.isHidden() is False
        assert win.app_update_btn.isVisible() is True
        assert getattr(win.app_update_btn, "_short_label", "") == "更新"

        # Expanded mode: always visible with text containing "检查更新"
        win._set_rail_collapsed(False)
        qapp.processEvents()
        assert win.app_update_btn.isHidden() is False
        assert win.app_update_btn.isVisible() is True
        assert "检查更新" in win.app_update_btn.text()

        # Positioned directly above accounts_btn ("账号") and _nav_buttons["control"] ("设置")
        ctrl_btn = win._nav_buttons["control"]
        assert getattr(win.accounts_btn, "_short_label", "") == "账号"
        assert getattr(ctrl_btn, "_short_label", "") == "设置"

        rail_layout = win.nav_rail.layout()
        rail_widgets = [
            rail_layout.itemAt(i).widget()
            for i in range(rail_layout.count())
            if rail_layout.itemAt(i).widget() is not None
        ]
        pos_update = rail_widgets.index(win.app_update_btn)
        pos_accounts = rail_widgets.index(win.accounts_btn)
        pos_ctrl = rail_widgets.index(ctrl_btn)
        assert pos_accounts == pos_update + 1
        assert pos_ctrl == pos_accounts + 1
    finally:
        win.shutdown()
        win.close()
        qapp.processEvents()


# ---------------------------------------------------------------------------
# 4. Startup auto-popup 1-click prompt & same-version dedup
# ---------------------------------------------------------------------------

def test_startup_background_update_auto_popup_and_dedup(qapp, tmp_path: Path, monkeypatch) -> None:
    win = _create_isolated_window(tmp_path, monkeypatch)
    try:
        win.resize(1260, 830)
        win.show()
        qapp.processEvents()

        win._enable_auto_update_popup_in_test = True
        newer = _make_release_info(version="1.0.3", current_version="1.0.2", update_available=True)

        win._on_background_app_update_checked(None, newer, None)
        qapp.processEvents()

        assert win.app_update_btn.isHidden() is False
        assert getattr(win.app_update_btn, "_badge_count", 0) == 1

        dlg = getattr(win, "_active_app_update_dialog", None)
        assert dlg is not None
        assert dlg.isVisible() is True
        assert "发布了 v1.0.3" in dlg.headline_label.text()
        assert dlg.btn_install.isVisible() is True
        assert dlg.btn_install.isEnabled() is True
        assert dlg.btn_install.text() == "一键更新"
        assert dlg.selected_variant() == "full"
        assert not dlg.variant_row_widget.isVisible()
        assert not dlg.notes_view.isVisible()
        assert not dlg.progress_bar.isVisible()

        # Dismiss dialog, then re-trigger the same version: must NOT re-open a second time
        dlg.close()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()
        assert getattr(win, "_active_app_update_dialog", None) is None

        win._on_background_app_update_checked(None, newer, None)
        qapp.processEvents()
        assert getattr(win, "_active_app_update_dialog", None) is None
        assert getattr(win.app_update_btn, "_badge_count", 0) == 1
    finally:
        active = getattr(win, "_active_app_update_dialog", None)
        if active is not None:
            try:
                active.close()
            except RuntimeError:
                pass
        win.shutdown()
        win.close()
        qapp.processEvents()


# ---------------------------------------------------------------------------
# 5. Full-only ZIP-free PowerShell build/ship/deliver contracts & UTF-8 BOM
# ---------------------------------------------------------------------------

def test_powershell_build_scripts_full_only_and_utf8_bom() -> None:
    scripts = (
        "build.ps1",
        "build_latest.ps1",
        "ship.ps1",
        "deliver.ps1",
        "tools/install_latest.ps1",
        "tools/build_installer.ps1",
    )
    texts: dict[str, str] = {}
    for name in scripts:
        path = REPO_ROOT / name
        assert path.is_file(), f"Missing required build script: {name}"
        raw = path.read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf"), f"{name} must start with UTF-8 BOM (\\xef\\xbb\\xbf)"
        assert not raw.startswith(b"\xef\xbb\xbf\xef\xbb\xbf"), f"{name} must not have duplicate UTF-8 BOM"
        texts[name] = raw.decode("utf-8-sig")

    # build.ps1 defaults to Full-only, builds Windows Setup EXE via build_installer.ps1, and never packs Windows .zip
    build_text = texts["build.ps1"]
    assert re.search(
        r"if\s*\(\s*-not\s+\$Full\s+-and\s+-not\s+\$Lite\s*\)\s*\{\s*\$Full\s*=\s*\$true\s*;\s*\$Lite\s*=\s*\$false\s*\}",
        build_text,
    ), "build.ps1 must default to $Full = $true; $Lite = $false"
    assert "$Full = $true; $Lite = $true" not in build_text
    assert "build_installer.ps1" in build_text
    assert "COZONE-Setup-win64-v$version.exe" in build_text
    assert "SHA256SUMS-win64.txt" in build_text
    assert "release_gate.py" in build_text
    assert "zipfile.ZipFile" not in build_text
    assert "Compress-Archive" not in build_text
    assert "CreateFromDirectory" not in build_text
    assert "COZONE-win64-lite-" not in build_text

    # build_latest.ps1 passes -Full explicitly, verifies COZONE-Setup-win64-v*.exe + SHA256SUMS-win64.txt, retires $lite
    latest_text = texts["build_latest.ps1"]
    assert "-Full" in latest_text
    assert "$lite" not in latest_text.lower()
    assert "COZONE-Setup-win64-v$version.exe" in latest_text
    assert "SHA256SUMS-win64.txt" in latest_text
    assert "COZONE-win64-v" not in latest_text

    # ship.ps1 builds Full only, ships Setup EXE + SHA256SUMS-win64.txt, and never packages Windows .zip
    ship_text = texts["ship.ps1"]
    assert "build.ps1 -Full" in ship_text
    assert "-Full -Lite" not in ship_text
    assert "COZONE-Setup-win64-v$Version.exe" in ship_text
    assert "SHA256SUMS-win64.txt" in ship_text
    assert "zipfile.ZipFile" not in ship_text
    assert "Compress-Archive" not in ship_text
    assert "CreateFromDirectory" not in ship_text
    assert "COZONE-win64-lite-" not in ship_text

    # deliver.ps1 delivers COZONE-Setup-win64-v$Version.exe + SHA256SUMS-win64.txt with zero Windows .zip packaging
    deliver_text = texts["deliver.ps1"]
    assert "$litezip" not in deliver_text.lower()
    assert "COZONE-win64-lite-" not in deliver_text
    assert "COZONE-Setup-win64-v$Version.exe" in deliver_text
    assert "SHA256SUMS-win64.txt" in deliver_text
    assert "COZONE-win64-v$Version.zip" not in deliver_text
    assert "ZipFile::OpenRead" not in deliver_text
    assert "Compress-Archive" not in deliver_text
    assert "CreateFromDirectory" not in deliver_text

    # tools/install_latest.ps1 and tools/build_installer.ps1 target COZONE-Setup-win64-v*.exe + SHA256SUMS-win64.txt
    install_text = texts["tools/install_latest.ps1"]
    assert "COZONE-Setup-win64-v$Version.exe" in install_text
    assert "SHA256SUMS-win64.txt" in install_text
    assert "COZONE-win64-v" not in install_text
    assert "[string]$Zip" not in install_text

    installer_text = texts["tools/build_installer.ps1"]
    assert "COZONE-Setup-win64-v$version.exe" in installer_text
    assert "SHA256SUMS-win64.txt" in installer_text
