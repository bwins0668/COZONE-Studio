"""COZONE Studio v1.0.5 S18 offline regression suite for AppUpdater & AppUpdateDialog.

100% offline: uses local temp directories, in-memory/chunked mock Release fetchers,
and isolated fake install/APPDATA sandboxes. Never makes live GitHub requests and
never touches real user install or profile directories.
"""
from __future__ import annotations

import ctypes
import hashlib
import io
import json
import os
import struct
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication

from cozone.core import app_updater
from cozone.gui import qthreads as QT
from cozone.gui.studio import app_update_dialog
from cozone.gui.studio.app_update_dialog import AppUpdateDialog
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests import qt_helpers

_RELEASE_BASE = "https://github.com/bwins0668/COZONE-Studio/releases/download"


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_info(
    *,
    version: str = "1.0.5",
    current_version: str = "1.0.4",
    archive_size: int = 1024,
    sha256_name: str = "SHA256SUMS-win64.txt",
    include_sha256: bool = True,
    update_available: bool | None = None,
    expected_sha256: str = "",
    asset_name: str | None = None,
) -> app_updater.AppReleaseInfo:
    tag = f"v{version}"
    full_name = asset_name if asset_name is not None else f"COZONE-Setup-win64-{tag}.exe"
    if update_available is None:
        update_available = app_updater.is_newer_version(version, current_version)
    kwargs = dict(
        version=version,
        tag_name=tag,
        html_url=f"https://github.com/bwins0668/COZONE-Studio/releases/tag/{tag}",
        body="",
        published_at="2026-12-13T00:00:00Z",
        full_asset_url=f"{_RELEASE_BASE}/{tag}/{full_name}",
        full_asset_name=full_name,
        full_asset_size=archive_size,
        lite_asset_url="",
        lite_asset_name="",
        lite_asset_size=0,
        sha256_url=f"{_RELEASE_BASE}/{tag}/{sha256_name}" if include_sha256 else "",
        update_available=update_available,
        current_version=current_version,
        current_variant="full",
    )
    if expected_sha256 and hasattr(app_updater.AppReleaseInfo, "expected_sha256"):
        kwargs["expected_sha256"] = expected_sha256
    return app_updater.AppReleaseInfo(**kwargs)


def _mock_resp(body: bytes, url: str, status: int = 200) -> SimpleNamespace:
    return SimpleNamespace(
        status_code=status,
        content=body,
        headers={"Content-Length": str(len(body))},
        url=url,
    )


def _relative_luminance(color: QColor) -> float:
    def _lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * _lin(color.redF())
        + 0.7152 * _lin(color.greenF())
        + 0.0722 * _lin(color.blueF())
    )


def _contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    l1 = _relative_luminance(QColor(fg_hex))
    l2 = _relative_luminance(QColor(bg_hex))
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def _open_exclusive_win32(path: Path) -> int:
    """Open ``path`` with zero sharing (blocks Move-Item/Remove-Item on Windows)."""
    kernel32 = ctypes.windll.kernel32
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x80
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = kernel32.CreateFileW(
        str(path),
        GENERIC_READ | GENERIC_WRITE,
        0,  # dwShareMode=0 -> exclusive lock, blocks rename/delete/read
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    assert handle not in (None, 0, INVALID_HANDLE_VALUE), f"CreateFileW failed for {path}"
    return int(handle)


def _close_win32_handle(handle: int) -> None:
    ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))


# ====================================================================== 1. SHA-256 strict verification


def test_select_sha256_url_prefers_win64_manifest() -> None:
    assets = [
        {
            "name": "COZONE-win64-v1.0.5.zip",
            "size": 900,
            "browser_download_url": f"{_RELEASE_BASE}/v1.0.5/COZONE-win64-v1.0.5.zip",
        },
        {
            "name": "COZONE-Setup-win64-v1.0.5.exe",
            "size": 1000,
            "browser_download_url": f"{_RELEASE_BASE}/v1.0.5/COZONE-Setup-win64-v1.0.5.exe",
        },
        {
            "name": "SHA256SUMS.txt",
            "size": 128,
            "browser_download_url": f"{_RELEASE_BASE}/v1.0.5/SHA256SUMS.txt",
        },
        {
            "name": "SHA256SUMS-win64.txt",
            "size": 128,
            "browser_download_url": f"{_RELEASE_BASE}/v1.0.5/SHA256SUMS-win64.txt",
        },
    ]
    picked = app_updater._select_sha256_url(assets, sys_platform="win32")
    assert picked.endswith("SHA256SUMS-win64.txt")
    selected = app_updater.select_release_asset(assets, "full", sys_platform="win32")
    assert selected is not None
    assert selected["name"] == "COZONE-Setup-win64-v1.0.5.exe"
    assert app_updater.select_release_asset(assets[:1], "full", sys_platform="win32") is None


def test_rejects_missing_sha256sums_manifest_and_missing_entry(tmp_path: Path) -> None:
    valid_exe = app_updater.make_minimal_pe_bytes(b"COZONE-SETUP-105")

    # 1) Empty sha256_url MUST be rejected immediately
    info_no_sha = _make_info(version="1.0.5", current_version="1.0.4", archive_size=len(valid_exe), include_sha256=False)
    stage_a = tmp_path / "no_sha"
    with pytest.raises(app_updater.AppUpdateError, match="SHA256SUMS"):
        app_updater.download_and_stage_release(
            info_no_sha,
            staging_root=stage_a,
            fetcher=lambda u, **_k: _mock_resp(valid_exe, u),
            run_selfcheck=False,
            sys_platform="win32",
        )
    assert list(stage_a.rglob("*.part")) == []
    assert list(stage_a.rglob("*.exe")) == []

    # 2) HTTP 404 for SHA256SUMS-win64.txt MUST be rejected
    info_404 = _make_info(version="1.0.5", current_version="1.0.4", archive_size=len(valid_exe))
    stage_b = tmp_path / "sha_404"

    def fetch_404(url: str, **_kw):
        if "SHA256SUMS" in url:
            return _mock_resp(b"Not Found", url, status=404)
        return _mock_resp(valid_exe, url)

    with pytest.raises(app_updater.AppUpdateError):
        app_updater.download_and_stage_release(
            info_404,
            staging_root=stage_b,
            fetcher=fetch_404,
            run_selfcheck=False,
            sys_platform="win32",
        )
    assert list(stage_b.rglob("*.part")) == []
    assert list(stage_b.rglob("*.exe")) == []

    # 3) SHA256SUMS-win64.txt missing target .exe filename MUST be rejected
    stage_c = tmp_path / "sha_missing_entry"

    def fetch_other_entry(url: str, **_kw):
        if "SHA256SUMS" in url:
            return _mock_resp((f"{'a' * 64}  COZONE-Setup-win64-v1.0.4.exe\n").encode("utf-8"), url)
        return _mock_resp(valid_exe, url)

    with pytest.raises(app_updater.AppUpdateError, match="SHA256SUMS|校验"):
        app_updater.download_and_stage_release(
            info_404,
            staging_root=stage_c,
            fetcher=fetch_other_entry,
            run_selfcheck=False,
            sys_platform="win32",
        )
    assert list(stage_c.rglob("*.part")) == []
    assert list(stage_c.rglob("*.exe")) == []

    # 4) Legacy Windows .zip asset MUST be rejected before any download
    legacy_zip_info = _make_info(
        version="1.0.5",
        current_version="1.0.4",
        archive_size=len(valid_exe),
        asset_name="COZONE-win64-v1.0.5.zip",
    )
    fetch_calls: list[str] = []
    with pytest.raises(app_updater.AppUpdateError, match="EXE|安装"):
        app_updater.download_and_stage_release(
            legacy_zip_info,
            staging_root=tmp_path / "legacy_zip_rejected",
            fetcher=lambda u, **_k: (fetch_calls.append(u), _mock_resp(valid_exe, u))[1],
            run_selfcheck=False,
            sys_platform="win32",
        )
    assert fetch_calls == []


def test_rejects_sha256_tampering_before_atomic_rename_and_cleans_part(tmp_path: Path) -> None:
    good_exe = app_updater.make_minimal_pe_bytes(b"ORIGINAL-SETUP-PAYLOAD-" * 32)
    tampered_exe = app_updater.make_minimal_pe_bytes(b"TAMPERED-SETUP-PAYLOAD-" * 32)
    expected_sha = hashlib.sha256(good_exe).hexdigest()
    info = _make_info(version="1.0.5", current_version="1.0.4", archive_size=len(tampered_exe))

    observed_during_download: dict[str, bool] = {}
    stage_root = tmp_path / "tampered"

    class _ChunkedTamperedResp:
        status_code = 200
        headers = {"Content-Length": str(len(tampered_exe))}

        def __init__(self, url: str) -> None:
            self.url = url

        def iter_content(self, chunk_size: int = 65536):
            mid = max(1, len(tampered_exe) // 2)
            yield tampered_exe[:mid]
            stage_dir = stage_root / "v1.0.5"
            observed_during_download["part_exists"] = (stage_dir / f"{info.full_asset_name}.part").is_file()
            observed_during_download["final_exists"] = (stage_dir / info.full_asset_name).is_file()
            yield tampered_exe[mid:]

        def close(self) -> None:
            pass

    def fetcher(url: str, **_kw):
        if "SHA256SUMS" in url:
            return _mock_resp(f"{expected_sha}  {info.full_asset_name}\n".encode("utf-8"), url)
        return _ChunkedTamperedResp(url)

    with pytest.raises(app_updater.AppUpdateError, match="SHA-256"):
        app_updater.download_and_stage_release(
            info,
            staging_root=stage_root,
            fetcher=fetcher,
            run_selfcheck=False,
            sys_platform="win32",
        )

    assert observed_during_download.get("part_exists") is True
    assert observed_during_download.get("final_exists") is False
    # After failure, BOTH .part and final .exe MUST NOT exist
    assert list(stage_root.rglob("*.part")) == []
    assert list(stage_root.rglob("*.exe")) == []


# ====================================================================== 2. 0-byte, corrupt/non-PE EXE, ZipSlip defense, downgrade


def test_rejects_zero_byte_archive_even_with_matching_sha256(tmp_path: Path) -> None:
    empty_bytes = b""
    empty_sha = hashlib.sha256(empty_bytes).hexdigest()
    info = _make_info(version="1.0.5", current_version="1.0.4", archive_size=0)
    stage_root = tmp_path / "zero_byte"

    def fetcher(url: str, **_kw):
        if "SHA256SUMS" in url:
            return _mock_resp(f"{empty_sha}  {info.full_asset_name}\n".encode("utf-8"), url)
        return _mock_resp(empty_bytes, url)

    with pytest.raises(app_updater.AppUpdateError, match="空|0"):
        app_updater.download_and_stage_release(
            info,
            staging_root=stage_root,
            fetcher=fetcher,
            run_selfcheck=False,
            sys_platform="win32",
        )
    assert list(stage_root.rglob("*.part")) == []
    assert list(stage_root.rglob("*.exe")) == []


@pytest.mark.parametrize(
    ("case_name", "bad_payload"),
    [
        ("truncated_short", b"MZ" + b"\x00" * 30),
        ("html_error_page", b"<!DOCTYPE html><html><body>502 Bad Gateway</body></html>" + b" " * 64),
        ("zip_disguised_as_exe", _make_zip_bytes({"COZONE/COZONE.exe": b"MZ-ZIP"})),
        (
            "bad_e_lfanew_too_small",
            b"MZ" + (b"\x00" * (0x3C - 2)) + struct.pack("<I", 0x20) + b"PE\x00\x00" + (b"\x00" * 64),
        ),
        (
            "bad_e_lfanew_out_of_bounds",
            b"MZ" + (b"\x00" * (0x3C - 2)) + struct.pack("<I", 0x1000) + b"PE\x00\x00" + (b"\x00" * 64),
        ),
        (
            "corrupt_pe_signature",
            b"MZ" + (b"\x00" * (0x3C - 2)) + struct.pack("<I", 0x40) + b"NE\x00\x00" + (b"\x00" * 64),
        ),
    ],
)
def test_rejects_corrupt_or_non_pe_exe_before_rename(tmp_path: Path, case_name: str, bad_payload: bytes) -> None:
    bad_sha = hashlib.sha256(bad_payload).hexdigest()
    info = _make_info(version="1.0.5", current_version="1.0.4", archive_size=len(bad_payload))
    stage_root = tmp_path / f"bad_pe_{case_name}"
    observed: dict[str, bool] = {}

    class _ChunkedBadPeResp:
        status_code = 200
        headers = {"Content-Length": str(len(bad_payload))}

        def __init__(self, url: str) -> None:
            self.url = url

        def iter_content(self, chunk_size: int = 65536):
            mid = max(1, len(bad_payload) // 2)
            yield bad_payload[:mid]
            stage_dir = stage_root / "v1.0.5"
            observed["part_exists"] = (stage_dir / f"{info.full_asset_name}.part").is_file()
            observed["final_exists"] = (stage_dir / info.full_asset_name).is_file()
            yield bad_payload[mid:]

        def close(self) -> None:
            pass

    def fetcher(url: str, **_kw):
        if "SHA256SUMS" in url:
            return _mock_resp(f"{bad_sha}  {info.full_asset_name}\n".encode("utf-8"), url)
        return _ChunkedBadPeResp(url)

    with pytest.raises(app_updater.AppUpdateError, match="PE|MZ|可执行"):
        app_updater.download_and_stage_release(
            info,
            staging_root=stage_root,
            fetcher=fetcher,
            run_selfcheck=False,
            sys_platform="win32",
        )
    assert observed.get("part_exists") is True
    assert observed.get("final_exists") is False
    assert list(stage_root.rglob("*.part")) == []
    assert list(stage_root.rglob("*.exe")) == []


def test_rejects_corrupt_zip_crc_via_testzip_before_rename(tmp_path: Path) -> None:
    valid_zip = _make_zip_bytes(
        {
            "COZONE/COZONE.exe": b"MZ-PAYLOAD-" + (b"A" * 2048),
            "COZONE/_internal/mod.bin": b"B" * 1024,
        }
    )
    corrupt = bytearray(valid_zip)
    # Flip bytes inside the first compressed entry payload so ZipFile opens but testzip() detects CRC error
    marker = corrupt.index(b"COZONE/COZONE.exe") + len(b"COZONE/COZONE.exe") + 12
    corrupt[marker] ^= 0xFF
    corrupt_bytes = bytes(corrupt)
    # Confirm testzip() genuinely catches this corruption
    with zipfile.ZipFile(io.BytesIO(corrupt_bytes), "r") as zf:
        assert zf.testzip() is not None

    corrupt_path = tmp_path / "corrupt.zip"
    corrupt_path.write_bytes(corrupt_bytes)
    with pytest.raises(app_updater.AppUpdateError, match="ZIP|损坏|校验"):
        app_updater._validate_zip_archive(corrupt_path)


@pytest.mark.parametrize(
    "bad_entry",
    [
        "../evil.dll",
        "COZONE/../../escape.exe",
        "C:\\Windows\\evil.dll",
        "D:/root_escape.txt",
        "/etc/passwd",
        "\\\\server\\share\\evil.dll",
    ],
)
def test_rejects_zip_path_traversal_dotdot_and_drive_root(tmp_path: Path, bad_entry: str) -> None:
    slip_zip = _make_zip_bytes({bad_entry: b"bad", "COZONE/COZONE.exe": b"MZ"})
    zip_path = tmp_path / "zipslip.zip"
    zip_path.write_bytes(slip_zip)
    dest_dir = tmp_path / "extracted"

    with pytest.raises(app_updater.AppUpdateError, match="ZipSlip|穿越|盘符|绝对路径"):
        app_updater._safe_extract_zip(zip_path, dest_dir)
    assert not dest_dir.exists()


def test_rejects_downgrade_unless_allow_downgrade_true(tmp_path: Path) -> None:
    pkg_exe = app_updater.make_minimal_pe_bytes(b"SETUP-PAYLOAD-104")
    pkg_sha = hashlib.sha256(pkg_exe).hexdigest()
    downgrade_info = _make_info(
        version="1.0.4",
        current_version="1.0.5",
        archive_size=len(pkg_exe),
        update_available=False,
    )
    fetch_calls: list[str] = []

    def fetcher(url: str, **_kw):
        fetch_calls.append(url)
        if "SHA256SUMS" in url:
            return _mock_resp(f"{pkg_sha}  {downgrade_info.full_asset_name}\n".encode("utf-8"), url)
        return _mock_resp(pkg_exe, url)

    # Default allow_downgrade=False MUST reject before any download
    with pytest.raises(app_updater.AppUpdateError, match="降级"):
        app_updater.download_and_stage_release(
            downgrade_info,
            staging_root=tmp_path / "downgrade_denied",
            fetcher=fetcher,
            run_selfcheck=False,
            sys_platform="win32",
        )
    assert fetch_calls == []

    # Explicit allow_downgrade=True succeeds and stages verified Setup EXE
    staged = app_updater.download_and_stage_release(
        downgrade_info,
        staging_root=tmp_path / "downgrade_allowed",
        fetcher=fetcher,
        run_selfcheck=False,
        allow_downgrade=True,
        sys_platform="win32",
    )
    assert staged.name == "COZONE-Setup-win64-v1.0.4.exe"
    assert staged.read_bytes() == pkg_exe
    assert app_updater._lookup_verified_setup(staged) == pkg_sha


# ====================================================================== 3. Cancel .part cleanup, Inno Setup handoff & atomic helper scripts


def test_cancel_mid_download_cleans_part_immediately(tmp_path: Path) -> None:
    valid_exe = app_updater.make_minimal_pe_bytes(b"X" * 16384)
    valid_sha = hashlib.sha256(valid_exe).hexdigest()
    info = _make_info(version="1.0.5", current_version="1.0.4", archive_size=len(valid_exe))
    stage_root = tmp_path / "cancel_stage"
    cancelled = threading.Event()
    saw_part = [False]

    class _StreamResp:
        status_code = 200
        headers = {"Content-Length": str(len(valid_exe))}

        def __init__(self, url: str) -> None:
            self.url = url

        def iter_content(self, chunk_size: int = 65536):
            yield valid_exe[:1024]
            part = stage_root / "v1.0.5" / f"{info.full_asset_name}.part"
            saw_part[0] = part.is_file()
            cancelled.set()
            yield valid_exe[1024:]

        def close(self) -> None:
            pass

    def fetcher(url: str, **_kw):
        if "SHA256SUMS" in url:
            return _mock_resp(f"{valid_sha}  {info.full_asset_name}\n".encode("utf-8"), url)
        return _StreamResp(url)

    with pytest.raises(app_updater.AppUpdateError, match="取消"):
        app_updater.download_and_stage_release(
            info,
            staging_root=stage_root,
            fetcher=fetcher,
            cancel_check=cancelled.is_set,
            run_selfcheck=False,
            sys_platform="win32",
        )

    assert saw_part[0] is True
    assert list(stage_root.rglob("*.part")) == []
    assert list(stage_root.rglob("*.exe")) == []


def test_apply_staged_setup_exe_inno_flags_and_toctou_tamper_rejection(tmp_path: Path) -> None:
    setup_bytes = app_updater.make_minimal_pe_bytes(b"VALID-INNO-SETUP-105" * 16)
    setup_sha = hashlib.sha256(setup_bytes).hexdigest()
    info = _make_info(version="1.0.5", current_version="1.0.4", archive_size=len(setup_bytes))
    stage_root = tmp_path / "setup_stage"

    def fetcher(url: str, **_kw):
        if "SHA256SUMS" in url:
            return _mock_resp(f"{setup_sha}  {info.full_asset_name}\n".encode("utf-8"), url)
        return _mock_resp(setup_bytes, url)

    staged_exe = app_updater.download_and_stage_release(
        info,
        staging_root=stage_root,
        fetcher=fetcher,
        run_selfcheck=False,
        sys_platform="win32",
    )
    assert staged_exe.name == "COZONE-Setup-win64-v1.0.5.exe"

    target_dir = tmp_path / "Programs" / "COZONE"
    launched_cmds: list[list[str]] = []

    res_on = app_updater.apply_staged_update(
        staged_exe,
        version="1.0.5",
        pid=43210,
        sys_platform="win32",
        create_shortcut=True,
        install_dir=target_dir,
        launcher=lambda cmd, **_kw: launched_cmds.append(list(cmd)),
    )
    assert res_on["mode"] == "windows_setup"
    assert res_on["launched"] is True
    assert res_on["should_exit"] is True
    assert res_on["sha256"] == setup_sha
    assert launched_cmds[-1] == [
        str(staged_exe.resolve()),
        "/CURRENTUSER",
        "/SILENT",
        "/SP-",
        "/NOCANCEL",
        "/CLOSEAPPLICATIONS",
        "/UPDATE",
        "/WAITPID=43210",
        f"/DIR={target_dir.resolve()}",
        "/TASKS=desktopicon",
    ]

    res_off = app_updater.apply_staged_update(
        staged_exe,
        version="1.0.5",
        pid=43210,
        sys_platform="win32",
        create_shortcut=False,
        install_dir=target_dir,
        launcher=lambda cmd, **_kw: launched_cmds.append(list(cmd)),
    )
    assert res_off["create_shortcut"] is False
    assert launched_cmds[-1][-1] == "/MERGETASKS=!desktopicon"

    # TOCTOU tamper between stage and apply MUST be rejected before launching!
    tampered = bytearray(staged_exe.read_bytes())
    tampered[-1] ^= 0xFF
    staged_exe.write_bytes(bytes(tampered))
    before_count = len(launched_cmds)
    with pytest.raises(app_updater.AppUpdateError, match="SHA-256|篡改"):
        app_updater.apply_staged_update(
            staged_exe,
            version="1.0.5",
            pid=43210,
            sys_platform="win32",
            install_dir=target_dir,
            launcher=lambda cmd, **_kw: launched_cmds.append(list(cmd)),
        )
    assert len(launched_cmds) == before_count


def test_windows_helper_scripts_atomic_utf8_bom_and_transactional_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localapp"))
    staged = tmp_path / "staged" / "COZONE"
    staged.mkdir(parents=True)
    (staged / "COZONE.exe").write_bytes(b"MZ-105")

    # Portable install helper script
    portable_dir = tmp_path / "fake_install" / "COZONE"
    portable_dir.mkdir(parents=True)
    portable_exe = portable_dir / "COZONE.exe"
    portable_exe.write_bytes(b"MZ-104")

    res = app_updater.apply_staged_update(
        staged, version="1.0.5", current_exe=portable_exe, pid=999999, dry_run=True, sys_platform="win32"
    )
    script_path = Path(res["script_path"])
    raw = script_path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "Windows PS1 helper must be UTF-8 with BOM"
    text = raw.decode("utf-8-sig")
    assert ".rollback-" in text
    assert "aggregation_sources.json" in text
    assert list(script_path.parent.glob("*.tmp")) == []

    # Standard install helper script
    std_res = app_updater.apply_staged_update(
        staged, version="1.0.5", current_exe=None, pid=999999, dry_run=True, sys_platform="win32"
    )
    std_raw = Path(std_res["script_path"]).read_bytes()
    assert std_raw.startswith(b"\xef\xbb\xbf")


# ====================================================================== 4. Transactional swap, custom file preservation & file-lock rollback


def test_transactional_swap_preserves_custom_aggregation_sources_without_touching_appdata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_appdata = tmp_path / "isolated_appdata"
    appdata_cozone = fake_appdata / "COZONE"
    appdata_cozone.mkdir(parents=True)
    appdata_settings = appdata_cozone / "settings.json"
    appdata_agg = appdata_cozone / "aggregation_sources.json"
    appdata_settings.write_text('{"theme": "obsidian"}', encoding="utf-8")
    appdata_agg.write_text('{"scope": "appdata-must-stay-untouched"}', encoding="utf-8")
    monkeypatch.setenv("APPDATA", str(fake_appdata))
    settings_stat_before = (appdata_settings.read_bytes(), appdata_settings.stat().st_mtime_ns)
    agg_stat_before = (appdata_agg.read_bytes(), appdata_agg.stat().st_mtime_ns)

    install_dir = tmp_path / "fake_install" / "COZONE"
    install_dir.mkdir(parents=True)
    (install_dir / "COZONE.exe").write_bytes(b"OLD-EXE-104")
    (install_dir / "old_only.dll").write_bytes(b"OLD-DLL")
    custom_agg_payload = json.dumps(
        {"schema": 1, "sources": [{"id": "custom-1", "name": "My Private Feed"}]},
        ensure_ascii=False,
    ).encode("utf-8")
    (install_dir / "aggregation_sources.json").write_bytes(custom_agg_payload)

    staged_dir = tmp_path / "staged" / "COZONE"
    staged_dir.mkdir(parents=True)
    (staged_dir / "COZONE.exe").write_bytes(b"NEW-EXE-105")
    (staged_dir / "new_only.dll").write_bytes(b"NEW-DLL")

    result = app_updater.transactional_swap_install_dir(staged_dir, install_dir, timestamp="20261213000001")
    assert result["rolled_back"] is False
    assert "aggregation_sources.json" in result["preserved_files"]
    assert (install_dir / "COZONE.exe").read_bytes() == b"NEW-EXE-105"
    assert (install_dir / "new_only.dll").read_bytes() == b"NEW-DLL"
    assert not (install_dir / "old_only.dll").exists()
    assert (install_dir / "aggregation_sources.json").read_bytes() == custom_agg_payload
    # Rollback backup directory is cleaned up after successful commit
    assert not list(install_dir.parent.glob("COZONE.rollback-*"))
    # Isolated APPDATA\COZONE untouched
    assert (appdata_settings.read_bytes(), appdata_settings.stat().st_mtime_ns) == settings_stat_before
    assert (appdata_agg.read_bytes(), appdata_agg.stat().st_mtime_ns) == agg_stat_before


def test_transactional_swap_file_lock_and_mid_swap_failure_auto_rollback(tmp_path: Path) -> None:
    install_dir = tmp_path / "lock_install" / "COZONE"
    install_dir.mkdir(parents=True)
    (install_dir / "COZONE.exe").write_bytes(b"PRIOR-EXE-104")
    locked_dll = install_dir / "Qt6Core.dll"
    locked_dll.write_bytes(b"PRIOR-DLL-104")
    custom_agg = b'{"custom": true, "keep": "always"}'
    (install_dir / "aggregation_sources.json").write_bytes(custom_agg)

    staged_dir = tmp_path / "lock_staged" / "COZONE"
    staged_dir.mkdir(parents=True)
    (staged_dir / "COZONE.exe").write_bytes(b"NEW-EXE-105")
    (staged_dir / "Qt6Core.dll").write_bytes(b"NEW-DLL-105")

    # Case A: Real Windows exclusive file/DLL lock blocks moving current install dir
    if os.name == "nt":
        handle = _open_exclusive_win32(locked_dll)
        try:
            with pytest.raises(app_updater.AppUpdateError):
                app_updater.transactional_swap_install_dir(
                    staged_dir, install_dir, timestamp="20261213000002"
                )
        finally:
            _close_win32_handle(handle)
        assert (install_dir / "COZONE.exe").read_bytes() == b"PRIOR-EXE-104"
        assert locked_dll.read_bytes() == b"PRIOR-DLL-104"
        assert (install_dir / "aggregation_sources.json").read_bytes() == custom_agg
        assert not list(install_dir.parent.glob("COZONE.rollback-*"))

    # Case B: Failure MID-SWAP after old dir moved to .rollback-<ts> and partial new dir created
    rollback_seen: list[Path] = []

    def _fail_mid_swap(deployed_dir: Path) -> None:
        rbs = list(deployed_dir.parent.glob("COZONE.rollback-*"))
        rollback_seen.extend(rbs)
        raise PermissionError("Simulated mid-swap DLL lock failure")

    with pytest.raises(app_updater.AppUpdateError, match="回滚|rollback"):
        app_updater.transactional_swap_install_dir(
            staged_dir,
            install_dir,
            timestamp="20261213000003",
            post_deploy_hook=_fail_mid_swap,
        )

    assert len(rollback_seen) == 1
    assert ".rollback-20261213000003" in rollback_seen[0].name
    # Prior version MUST be restored 100% intact with zero leftover rollback dir
    assert (install_dir / "COZONE.exe").read_bytes() == b"PRIOR-EXE-104"
    assert locked_dll.read_bytes() == b"PRIOR-DLL-104"
    assert (install_dir / "aggregation_sources.json").read_bytes() == custom_agg
    assert not list(install_dir.parent.glob("COZONE.rollback-*"))


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell script execution test")
def test_windows_ps1_script_real_swap_preservation_and_lock_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_appdata = tmp_path / "ps_appdata"
    (fake_appdata / "COZONE").mkdir(parents=True)
    appdata_sentinel = fake_appdata / "COZONE" / "settings.json"
    appdata_sentinel.write_text('{"untouched": 1}', encoding="utf-8")
    monkeypatch.setenv("APPDATA", str(fake_appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "ps_localappdata"))

    # 1) Real PowerShell swap success + custom aggregation_sources.json preservation
    install_dir = tmp_path / "ps_ok" / "COZONE"
    install_dir.mkdir(parents=True)
    (install_dir / "COZONE.exe").write_bytes(b"V104-EXE")
    (install_dir / "aggregation_sources.json").write_text('{"user_source": "kept"}', encoding="utf-8")

    staged_dir = tmp_path / "ps_ok_staged" / "COZONE"
    staged_dir.mkdir(parents=True)
    (staged_dir / "COZONE.exe").write_bytes(b"V105-EXE")
    (staged_dir / "feature.dat").write_bytes(b"V105-DATA")

    res = app_updater.apply_staged_update(
        staged_dir,
        version="1.0.5",
        current_exe=install_dir / "COZONE.exe",
        pid=999999,
        dry_run=True,
        sys_platform="win32",
    )
    proc = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            res["script_path"],
            "-SkipLaunch",
            "-SkipShortcuts",
            "-RetryAttempts",
            "2",
            "-RetryDelayMs",
            "50",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, f"PS1 failed: {proc.stderr or proc.stdout}"
    assert (install_dir / "COZONE.exe").read_bytes() == b"V105-EXE"
    assert (install_dir / "feature.dat").read_bytes() == b"V105-DATA"
    assert (install_dir / "aggregation_sources.json").read_text(encoding="utf-8") == '{"user_source": "kept"}'
    assert not list(install_dir.parent.glob("COZONE.rollback-*"))
    assert appdata_sentinel.read_text(encoding="utf-8") == '{"untouched": 1}'

    # 2) Real PowerShell mid-swap failure auto-rollback restores prior version 100% intact
    rb_install = tmp_path / "ps_rb" / "COZONE"
    rb_install.mkdir(parents=True)
    (rb_install / "COZONE.exe").write_bytes(b"PRIOR-V104")
    (rb_install / "aggregation_sources.json").write_text('{"rb_keep": 42}', encoding="utf-8")

    rb_staged = tmp_path / "ps_rb_staged" / "COZONE"
    rb_staged.mkdir(parents=True)
    (rb_staged / "COZONE.exe").write_bytes(b"TEMP-EXE")
    res_rb = app_updater.apply_staged_update(
        rb_staged,
        version="1.0.5",
        current_exe=rb_install / "COZONE.exe",
        pid=999999,
        dry_run=True,
        sys_platform="win32",
    )
    # Simulate corrupt/incomplete deploy: remove staged COZONE.exe after script generation so
    # script moves rb_install -> .rollback-<ts>, moves rb_staged -> rb_install, detects missing
    # COZONE.exe mid-swap, deletes partial rb_install, and automatically rolls back .rollback-<ts>!
    (rb_staged / "COZONE.exe").unlink()
    proc_rb = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            res_rb["script_path"],
            "-SkipLaunch",
            "-SkipShortcuts",
            "-RetryAttempts",
            "2",
            "-RetryDelayMs",
            "50",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc_rb.returncode != 0
    assert (rb_install / "COZONE.exe").read_bytes() == b"PRIOR-V104"
    assert (rb_install / "aggregation_sources.json").read_text(encoding="utf-8") == '{"rb_keep": 42}'
    assert not list(rb_install.parent.glob("COZONE.rollback-*"))

    # 3) Real Windows exclusive DLL lock prevents corruption and preserves prior version intact
    lock_install = tmp_path / "ps_lock" / "COZONE"
    lock_install.mkdir(parents=True)
    (lock_install / "COZONE.exe").write_bytes(b"LOCKED-V104")
    dll_path = lock_install / "avcodec.dll"
    dll_path.write_bytes(b"LOCKED-DLL-BYTES")
    (lock_install / "aggregation_sources.json").write_text('{"locked_keep": true}', encoding="utf-8")

    lock_staged = tmp_path / "ps_lock_staged" / "COZONE"
    lock_staged.mkdir(parents=True)
    (lock_staged / "COZONE.exe").write_bytes(b"V105-EXE")

    res_lock = app_updater.apply_staged_update(
        lock_staged,
        version="1.0.5",
        current_exe=lock_install / "COZONE.exe",
        pid=999999,
        dry_run=True,
        sys_platform="win32",
    )
    handle = _open_exclusive_win32(dll_path)
    try:
        proc_lock = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                res_lock["script_path"],
                "-SkipLaunch",
                "-SkipShortcuts",
                "-RetryAttempts",
                "2",
                "-RetryDelayMs",
                "50",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    finally:
        _close_win32_handle(handle)
    assert proc_lock.returncode != 0
    assert (lock_install / "COZONE.exe").read_bytes() == b"LOCKED-V104"
    assert dll_path.read_bytes() == b"LOCKED-DLL-BYTES"
    assert (lock_install / "aggregation_sources.json").read_text(encoding="utf-8") == '{"locked_keep": true}'


# ====================================================================== 5. AppUpdateDialog 4-theme, diagnostics, retry & cancel


def test_dialog_4_themes_apply_theme_contrast_and_version_sha256_display(qapp: QApplication) -> None:
    assert not hasattr(app_update_dialog, "_ORPHANS")
    sample_sha = "a1b2c3d4e5f60718293a4b5c6d7e8f90" * 2
    info = _make_info(
        version="1.0.5",
        current_version="1.0.4",
        archive_size=142_000_000,
        expected_sha256=sample_sha,
    )
    fake_host = SimpleNamespace(s=SimpleNamespace(proxy_for=lambda _n: ""))
    orig_theme = studio_theme.name
    dlg = AppUpdateDialog(fake_host, preloaded_info=info)
    try:
        assert callable(getattr(dlg, "apply_theme", None))
        assert callable(getattr(dlg, "_unbind_theme", None))
        assert "1.0.4" in dlg.current_label.text()
        assert "1.0.5" in dlg.target_label.text()
        assert sample_sha[:16] in dlg.sha256_label.text()

        dlg.show()
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=qapp)
            qapp.processEvents()
            assert dlg._applied_theme == theme_name

            colors = dlg.theme_palette_tokens()
            assert _contrast_ratio(colors["text"], colors["card"]) >= 4.5, f"{theme_name} text/card"
            assert _contrast_ratio(colors["muted"], colors["card"]) >= 4.5, f"{theme_name} muted/card"
            assert _contrast_ratio(colors["sha_fg"], colors["sha_bg"]) >= 4.5, f"{theme_name} sha"
            assert _contrast_ratio(colors["err_fg"], colors["err_bg"]) >= 4.5, f"{theme_name} error"
    finally:
        dlg.close()
        studio_theme.apply(orig_theme, app=qapp)
        qapp.processEvents()


def test_dialog_error_diagnostics_and_retry_download_button(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good_exe = app_updater.make_minimal_pe_bytes(b"COZONE-SETUP-105")
    good_sha = hashlib.sha256(good_exe).hexdigest()
    info = _make_info(version="1.0.5", current_version="1.0.4", archive_size=len(good_exe))
    fake_host = SimpleNamespace(s=SimpleNamespace(proxy_for=lambda _n: ""))

    attempts = [0]
    applied_calls: list[tuple[Path, str, bool]] = []
    quit_called = [False]

    def mock_download(rel_info, **kw):
        attempts[0] += 1
        sha_cb = kw.get("sha256_cb")
        if callable(sha_cb):
            sha_cb(good_sha)
        if attempts[0] == 1:
            raise app_updater.AppUpdateError("SHA-256 校验失败: 期望 aaaa…，实际 bbbb…")
        staged_exe = tmp_path / "retry_staged" / rel_info.full_asset_name
        staged_exe.parent.mkdir(parents=True, exist_ok=True)
        staged_exe.write_bytes(good_exe)
        return staged_exe

    monkeypatch.setattr(app_update_dialog, "download_and_stage_release", mock_download)
    monkeypatch.setattr(
        app_update_dialog,
        "apply_staged_update",
        lambda d, *, version, create_shortcut=True, **_k: (
            applied_calls.append((Path(d), version, bool(create_shortcut))),
            {"launched": True, "should_exit": True},
        )[1],
    )

    dlg = AppUpdateDialog(
        fake_host,
        preloaded_info=info,
        request_app_quit=lambda: quit_called.__setitem__(0, True),
        staging_root=tmp_path / "dlg_stage",
    )
    try:
        dlg.show()
        qapp.processEvents()
        assert not dlg.btn_retry.isVisible()
        assert not dlg.error_panel.isVisible()
        assert ".zip" not in dlg.status_label.text().lower()

        # First attempt fails -> error diagnostics + "重试下载" visible
        dlg.start_install()
        deadline = time.monotonic() + 5.0
        while dlg._running() and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)
        qapp.processEvents()

        assert attempts[0] == 1
        assert dlg.error_panel.isVisible()
        assert "SHA-256" in dlg.error_label.text()
        assert dlg.btn_retry.isVisible()
        assert dlg.btn_retry.isEnabled()
        assert dlg.btn_retry.text() == "重试下载"
        assert good_sha[:16] in dlg.sha256_label.text()

        # Click "重试下载" -> succeeds cleanly and launches Setup EXE handoff
        dlg.btn_retry.click()
        deadline = time.monotonic() + 5.0
        while (dlg._running() or not quit_called[0]) and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)
        qapp.processEvents()

        assert attempts[0] == 2
        assert len(applied_calls) == 1
        assert applied_calls[0][0].name == "COZONE-Setup-win64-v1.0.5.exe"
        assert applied_calls[0][1] == "1.0.5"
        assert applied_calls[0][2] is True
        assert quit_called[0] is True
    finally:
        dlg.close()
        assert QT.wait_orphans(5000) is True
        qapp.processEvents()


def test_dialog_immediate_cancel_and_close_stops_check_and_apply_workers_and_cleans_part(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_host = SimpleNamespace(s=SimpleNamespace(proxy_for=lambda _n: ""))

    # 1) Immediate _CheckWorker cancellation on close
    check_gate = threading.Event()
    check_entered = threading.Event()

    def slow_check(**_kw):
        check_entered.set()
        check_gate.wait(2.0)
        return _make_info(version="1.0.5", current_version="1.0.4")

    monkeypatch.setattr(app_update_dialog, "check_latest_release", slow_check)
    dlg_check = AppUpdateDialog(fake_host, staging_root=tmp_path / "chk_stage")
    assert check_entered.wait(2.0)
    assert dlg_check._checking()
    dlg_check.close()
    qapp.processEvents()
    assert dlg_check._cancel_event.is_set()
    assert dlg_check._worker is None
    check_gate.set()
    assert QT.wait_orphans(5000) is True
    dlg_check.deleteLater()
    QCoreApplication.sendPostedEvents()
    qapp.processEvents()

    # 2) Immediate _ApplyWorker cancellation + .part cleanup on cancel_apply() and on close()
    stage_root = tmp_path / "apply_cancel_stage"
    part_created = threading.Event()
    download_gate = threading.Event()

    def slow_download(rel_info, **kw):
        s_root = Path(kw["staging_root"])
        s_dir = s_root / f"v{rel_info.version}"
        s_dir.mkdir(parents=True, exist_ok=True)
        part = s_dir / f"{rel_info.full_asset_name}.part"
        part.write_bytes(b"PARTIAL-DATA")
        part_created.set()
        cancel_check = kw.get("cancel_check")
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if callable(cancel_check) and cancel_check():
                    raise app_updater.AppUpdateError("已取消更新")
                if download_gate.wait(0.02):
                    break
            raise app_updater.AppUpdateError("已取消更新")
        finally:
            part.unlink(missing_ok=True)

    monkeypatch.setattr(app_update_dialog, "download_and_stage_release", slow_download)
    info = _make_info(version="1.0.5", current_version="1.0.4", archive_size=4096)

    # 2a) Explicit cancel_apply()
    dlg_apply = AppUpdateDialog(fake_host, preloaded_info=info, staging_root=stage_root)
    try:
        dlg_apply.show()
        dlg_apply.start_install()
        assert part_created.wait(2.0)
        assert dlg_apply._applying()
        dlg_apply.cancel_apply()
        qapp.processEvents()
        assert dlg_apply._cancel_event.is_set()
        assert dlg_apply._worker is None
        assert QT.wait_orphans(5000) is True
        assert list(stage_root.rglob("*.part")) == []
        assert dlg_apply.btn_retry.isVisible()
    finally:
        dlg_apply.close()
        qapp.processEvents()

    # 2b) Immediate closeEvent during active download
    part_created.clear()
    stage_root_close = tmp_path / "apply_close_stage"
    dlg_close = AppUpdateDialog(fake_host, preloaded_info=info, staging_root=stage_root_close)
    dlg_close.show()
    dlg_close.start_install()
    assert part_created.wait(2.0)
    assert dlg_close._applying()
    dlg_close.close()
    qapp.processEvents()
    assert dlg_close._cancel_event.is_set()
    assert dlg_close._worker is None
    assert not dlg_close.isVisible()
    assert QT.wait_orphans(5000) is True
    assert list(stage_root_close.rglob("*.part")) == []
    dlg_close.deleteLater()
    qapp.processEvents()
