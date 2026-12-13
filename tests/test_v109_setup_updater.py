"""COZONE Studio v1.0.9 Windows Setup EXE updater pipeline regression suite.

100% offline and sandboxed: uses a real local loopback ``ThreadingHTTPServer``,
synthetic minimal-PE payloads, injectable process launchers, and isolated temp
directories. Never makes live GitHub requests, never executes fake PE files, and
never touches real ``%APPDATA%\\COZONE`` or ``%LOCALAPPDATA%\\Programs\\COZONE``.
"""
from __future__ import annotations

import ctypes
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import threading
import zipfile

import pytest
import requests

from cozone.core import app_updater

_OFFICIAL_BASE = f"https://github.com/{app_updater.GITHUB_REPO}/releases/download"


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_setup_info(
    *,
    version: str = "1.0.9",
    current_version: str = "1.0.8",
    asset_size: int = 1024,
    include_sha256: bool = True,
    expected_sha256: str = "",
    current_variant: str = "full",
    full_asset_name: str | None = None,
    full_asset_url: str | None = None,
    sha256_url: str | None = None,
) -> app_updater.AppReleaseInfo:
    tag = f"v{version}"
    name = full_asset_name if full_asset_name is not None else f"COZONE-Setup-win64-{tag}.exe"
    url = full_asset_url if full_asset_url is not None else f"{_OFFICIAL_BASE}/{tag}/{name}"
    sums_url = (
        sha256_url
        if sha256_url is not None
        else (f"{_OFFICIAL_BASE}/{tag}/SHA256SUMS-win64.txt" if include_sha256 else "")
    )
    return app_updater.AppReleaseInfo(
        version=version,
        tag_name=tag,
        html_url=f"https://github.com/{app_updater.GITHUB_REPO}/releases/tag/{tag}",
        body="",
        published_at="2026-12-13T00:00:00Z",
        full_asset_url=url,
        full_asset_name=name,
        full_asset_size=asset_size,
        lite_asset_url="",
        lite_asset_name="",
        lite_asset_size=0,
        sha256_url=sums_url,
        update_available=app_updater.is_newer_version(version, current_version),
        current_version=current_version,
        current_variant=current_variant,
        expected_sha256=expected_sha256,
    )


class _LocalReleaseServer:
    """Real loopback HTTP server serving release assets over TCP with chunked streaming."""

    def __init__(self, routes: dict[str, tuple[int, bytes]]) -> None:
        self.routes = dict(routes)
        self.requests_received: list[str] = []
        self.chunk_size: int = 4096
        self.on_chunk_sent = None  # optional callable(path, sent_bytes)
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.requests_received.append(self.path)
                entry = outer.routes.get(self.path)
                if entry is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "9")
                    self.end_headers()
                    self.wfile.write(b"Not Found")
                    return
                status, payload = entry
                self.send_response(status)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                sent = 0
                step = max(1, outer.chunk_size)
                while sent < len(payload):
                    chunk = payload[sent : sent + step]
                    try:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return
                    sent += len(chunk)
                    if callable(outer.on_chunk_sent):
                        outer.on_chunk_sent(self.path, sent)

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_LocalReleaseServer":
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3.0)

    def fetcher(self, url: str, *, stream: bool = False, timeout: float = 15.0, **_kw):
        prefix = f"https://github.com/{app_updater.GITHUB_REPO}"
        assert url.startswith(prefix), f"Unexpected upstream URL: {url}"
        rel_path = url[len(prefix) :]
        local_url = f"http://127.0.0.1:{self.port}{rel_path}"
        return requests.get(local_url, stream=stream, timeout=timeout)


def _open_exclusive_win32(path: Path) -> int:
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
        0,
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    assert handle not in (None, 0, INVALID_HANDLE_VALUE), f"CreateFileW failed for {path}"
    return int(handle)


def _close_win32_handle(handle: int) -> None:
    ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))


# ====================================================================== 1. PE Header Helper & Validator


def test_make_minimal_pe_bytes_and_validate_pe_executable_valid(tmp_path: Path) -> None:
    minimal = app_updater.make_minimal_pe_bytes()
    assert len(minimal) == 68
    assert minimal[:2] == b"MZ"
    assert struct.unpack_from("<I", minimal, 0x3C)[0] == 0x40
    assert minimal[0x40:0x44] == b"PE\x00\x00"

    p_min = tmp_path / "minimal.exe"
    p_min.write_bytes(minimal)
    app_updater._validate_pe_executable(p_min)

    with_payload = app_updater.make_minimal_pe_bytes(b"INNO-SETUP-PAYLOAD-109" * 64)
    assert len(with_payload) == 68 + len(b"INNO-SETUP-PAYLOAD-109" * 64)
    p_pay = tmp_path / "payload.exe"
    p_pay.write_bytes(with_payload)
    app_updater._validate_pe_executable(p_pay)

    # Real-world PE binaries frequently use e_lfanew = 0x80 or 0x100
    pe_offset_80 = (
        b"MZ"
        + (b"\x00" * (0x3C - 2))
        + struct.pack("<I", 0x80)
        + (b"\x00" * (0x80 - 0x40))
        + b"PE\x00\x00"
        + b"BODY"
    )
    p_80 = tmp_path / "offset80.exe"
    p_80.write_bytes(pe_offset_80)
    app_updater._validate_pe_executable(p_80)


@pytest.mark.parametrize(
    ("label", "raw_bytes"),
    [
        ("empty", b""),
        ("truncated_mz", b"MZ\x00\x00"),
        ("truncated_67_bytes", app_updater.make_minimal_pe_bytes()[:67]),
        ("zip_archive", _make_zip_bytes({"COZONE/COZONE.exe": b"MZ" + b"\x00" * 100})),
        ("html_error_page", b"<!DOCTYPE html><html><body>502 Bad Gateway</body></html>" + b" " * 64),
        ("e_lfanew_zero", b"MZ" + (b"\x00" * 80)),
        (
            "e_lfanew_overlaps_dos",
            b"MZ" + (b"\x00" * (0x3C - 2)) + struct.pack("<I", 0x20) + b"PE\x00\x00" + (b"\x00" * 32),
        ),
        (
            "e_lfanew_past_eof",
            b"MZ" + (b"\x00" * (0x3C - 2)) + struct.pack("<I", 0x1000) + b"PE\x00\x00" + (b"\x00" * 32),
        ),
        (
            "e_lfanew_uint32_max",
            b"MZ" + (b"\x00" * (0x3C - 2)) + struct.pack("<I", 0xFFFFFFFF) + b"PE\x00\x00",
        ),
        (
            "wrong_pe_sig_ne",
            b"MZ" + (b"\x00" * (0x3C - 2)) + struct.pack("<I", 0x40) + b"NE\x00\x00" + (b"\x00" * 16),
        ),
        (
            "wrong_pe_sig_corrupt",
            b"MZ" + (b"\x00" * (0x3C - 2)) + struct.pack("<I", 0x40) + b"PE\x01\x00" + (b"\x00" * 16),
        ),
    ],
)
def test_validate_pe_executable_rejects_invalid_payloads(
    tmp_path: Path, label: str, raw_bytes: bytes
) -> None:
    bad = tmp_path / f"{label}.exe"
    bad.write_bytes(raw_bytes)
    with pytest.raises(app_updater.AppUpdateError):
        app_updater._validate_pe_executable(bad)


def test_validate_pe_executable_rejects_missing_and_directory(tmp_path: Path) -> None:
    with pytest.raises(app_updater.AppUpdateError):
        app_updater._validate_pe_executable(tmp_path / "does_not_exist.exe")
    folder = tmp_path / "not_a_file.exe"
    folder.mkdir()
    with pytest.raises(app_updater.AppUpdateError):
        app_updater._validate_pe_executable(folder)


# ====================================================================== 2. Windows ZIP-Free Asset Selection


def test_windows_asset_selection_never_selects_zip_and_keeps_macos_dmg() -> None:
    ver = "1.0.9"
    base = f"{_OFFICIAL_BASE}/v{ver}"
    mixed_assets = [
        {"name": f"COZONE-win64-v{ver}.zip", "size": 100_000, "browser_download_url": f"{base}/COZONE-win64-v{ver}.zip"},
        {"name": f"COZONE-win64-lite-v{ver}.zip", "size": 50_000, "browser_download_url": f"{base}/COZONE-win64-lite-v{ver}.zip"},
        {"name": f"COZONE-Setup-win64-v{ver}.exe", "size": 120_000, "browser_download_url": f"{base}/COZONE-Setup-win64-v{ver}.exe"},
        {"name": "SHA256SUMS.txt", "size": 128, "browser_download_url": f"{base}/SHA256SUMS.txt"},
        {"name": "SHA256SUMS-win64.txt", "size": 128, "browser_download_url": f"{base}/SHA256SUMS-win64.txt"},
        {"name": f"COZONE-macos-arm64-v{ver}.dmg", "size": 110_000, "browser_download_url": f"{base}/COZONE-macos-arm64-v{ver}.dmg"},
        {"name": "SHA256SUMS-macos.txt", "size": 128, "browser_download_url": f"{base}/SHA256SUMS-macos.txt"},
    ]

    # Windows selects ONLY COZONE-Setup-win64-v1.0.9.exe + SHA256SUMS-win64.txt
    win_full = app_updater.select_release_asset(mixed_assets, "full", sys_platform="win32")
    assert win_full is not None and win_full["name"] == f"COZONE-Setup-win64-v{ver}.exe"
    assert app_updater.select_release_asset(mixed_assets, "lite", sys_platform="win32") is None
    win_auto = app_updater.select_release_asset(mixed_assets, None, sys_platform="win32")
    assert win_auto is not None and win_auto["name"] == f"COZONE-Setup-win64-v{ver}.exe"
    assert app_updater._select_sha256_url(mixed_assets, sys_platform="win32").endswith("SHA256SUMS-win64.txt")

    # Release containing ONLY legacy Windows .zip MUST select None on Windows
    zip_only_assets = [a for a in mixed_assets if a["name"].endswith(".zip") or a["name"].startswith("SHA256SUMS")]
    assert app_updater.select_release_asset(zip_only_assets, "full", sys_platform="win32") is None
    zip_only_info = app_updater._build_release_info(
        tag_name=f"v{ver}",
        html_url=f"https://github.com/{app_updater.GITHUB_REPO}/releases/tag/v{ver}",
        body="",
        published_at="2026-12-13T00:00:00Z",
        assets=zip_only_assets,
        current_version="1.0.8",
        current_variant="full",
        sys_platform="win32",
    )
    assert zip_only_info.full_asset_url == ""
    assert not app_updater.is_windows_setup(zip_only_info)

    # macOS continues selecting .dmg + SHA256SUMS-macos.txt cleanly
    mac_full = app_updater.select_release_asset(mixed_assets, "full", sys_platform="darwin", machine="arm64")
    assert mac_full is not None and mac_full["name"] == f"COZONE-macos-arm64-v{ver}.dmg"
    assert app_updater._select_sha256_url(mixed_assets, sys_platform="darwin", machine="arm64").endswith(
        "SHA256SUMS-macos.txt"
    )


# ====================================================================== 3. download_and_stage_release via local HTTP server


def test_download_and_stage_release_exe_success_records_verified_hash(tmp_path: Path) -> None:
    app_updater._verified_setups.clear()
    pe_bytes = app_updater.make_minimal_pe_bytes(b"COZONE-SETUP-109-" * 512)
    pe_sha = hashlib.sha256(pe_bytes).hexdigest()
    exe_name = "COZONE-Setup-win64-v1.0.9.exe"
    sums_bytes = f"{pe_sha}  {exe_name}\n".encode("utf-8")

    routes = {
        "/releases/download/v1.0.9/SHA256SUMS-win64.txt": (200, sums_bytes),
        f"/releases/download/v1.0.9/{exe_name}": (200, pe_bytes),
    }
    info = _make_setup_info(
        version="1.0.9",
        current_version="1.0.8",
        asset_size=len(pe_bytes),
        expected_sha256=pe_sha,
    )
    stage_root = tmp_path / "stage_ok"
    progress_pcts: list[int] = []
    seen_sha: list[str] = []

    with _LocalReleaseServer(routes) as srv:
        staged = app_updater.download_and_stage_release(
            info,
            variant="lite",  # Lite user transparently upgrades to unified Setup EXE
            staging_root=stage_root,
            fetcher=srv.fetcher,
            progress_cb=lambda pct, _msg, _done, _tot: progress_pcts.append(pct),
            sha256_cb=seen_sha.append,
            sys_platform="win32",
        )

    assert staged == stage_root / "v1.0.9" / exe_name
    assert staged.is_file()
    assert staged.read_bytes() == pe_bytes
    assert list(stage_root.rglob("*.part")) == []
    assert seen_sha == [pe_sha]
    assert progress_pcts and progress_pcts[-1] == 100
    assert app_updater._verified_setups.get(str(staged.resolve())) == pe_sha


def test_download_and_stage_release_rejects_hash_mismatch_and_cleans_part(tmp_path: Path) -> None:
    app_updater._verified_setups.clear()
    pe_bytes = app_updater.make_minimal_pe_bytes(b"TAMPERED-PAYLOAD" * 256)
    wrong_sha = "f" * 64
    exe_name = "COZONE-Setup-win64-v1.0.9.exe"
    routes = {
        "/releases/download/v1.0.9/SHA256SUMS-win64.txt": (200, f"{wrong_sha}  {exe_name}\n".encode("utf-8")),
        f"/releases/download/v1.0.9/{exe_name}": (200, pe_bytes),
    }
    info = _make_setup_info(version="1.0.9", current_version="1.0.8", asset_size=len(pe_bytes))
    stage_root = tmp_path / "stage_bad_sha"

    with _LocalReleaseServer(routes) as srv:
        with pytest.raises(app_updater.AppUpdateError, match="SHA-256"):
            app_updater.download_and_stage_release(
                info,
                staging_root=stage_root,
                fetcher=srv.fetcher,
                sys_platform="win32",
            )

    assert list(stage_root.rglob("*.part")) == []
    assert list(stage_root.rglob("*.exe")) == []
    assert app_updater._verified_setups == {}


def test_download_and_stage_release_rejects_invalid_pe_even_with_matching_hash(tmp_path: Path) -> None:
    app_updater._verified_setups.clear()
    fake_html = b"<!DOCTYPE html><html><body>Not a PE executable</body></html>" + b"X" * 200
    fake_sha = hashlib.sha256(fake_html).hexdigest()
    exe_name = "COZONE-Setup-win64-v1.0.9.exe"
    routes = {
        "/releases/download/v1.0.9/SHA256SUMS-win64.txt": (200, f"{fake_sha}  {exe_name}\n".encode("utf-8")),
        f"/releases/download/v1.0.9/{exe_name}": (200, fake_html),
    }
    info = _make_setup_info(version="1.0.9", current_version="1.0.8", asset_size=len(fake_html))
    stage_root = tmp_path / "stage_bad_pe"

    with _LocalReleaseServer(routes) as srv:
        with pytest.raises(app_updater.AppUpdateError, match="PE"):
            app_updater.download_and_stage_release(
                info,
                staging_root=stage_root,
                fetcher=srv.fetcher,
                sys_platform="win32",
            )

    assert list(stage_root.rglob("*.part")) == []
    assert list(stage_root.rglob("*.exe")) == []
    assert app_updater._verified_setups == {}


def test_download_and_stage_release_cancel_event_cleans_part_immediately(tmp_path: Path) -> None:
    app_updater._verified_setups.clear()
    pe_bytes = app_updater.make_minimal_pe_bytes(b"STREAM-CHUNK-" * 20000)  # ~260 KB across multiple chunks
    pe_sha = hashlib.sha256(pe_bytes).hexdigest()
    exe_name = "COZONE-Setup-win64-v1.0.9.exe"
    routes = {
        "/releases/download/v1.0.9/SHA256SUMS-win64.txt": (200, f"{pe_sha}  {exe_name}\n".encode("utf-8")),
        f"/releases/download/v1.0.9/{exe_name}": (200, pe_bytes),
    }
    info = _make_setup_info(version="1.0.9", current_version="1.0.8", asset_size=len(pe_bytes))
    stage_root = tmp_path / "stage_cancel"
    cancel_evt = threading.Event()
    saw_part = [False]

    def _on_progress(_pct: int, _msg: str, done_b: int, _total_b: int) -> None:
        if done_b > 0 and not cancel_evt.is_set():
            part = stage_root / "v1.0.9" / f"{exe_name}.part"
            if part.is_file():
                saw_part[0] = True
            cancel_evt.set()

    with _LocalReleaseServer(routes) as srv:
        srv.chunk_size = 16384
        with pytest.raises(app_updater.AppUpdateError, match="取消"):
            app_updater.download_and_stage_release(
                info,
                staging_root=stage_root,
                fetcher=srv.fetcher,
                progress_cb=_on_progress,
                cancel_event=cancel_evt,
                sys_platform="win32",
            )

    assert saw_part[0] is True
    assert list(stage_root.rglob("*.part")) == []
    assert list(stage_root.rglob("*.exe")) == []
    assert app_updater._verified_setups == {}


def test_download_and_stage_release_downgrade_blocked_unless_allowed(tmp_path: Path) -> None:
    app_updater._verified_setups.clear()
    pe_bytes = app_updater.make_minimal_pe_bytes(b"V108-OLDER" * 128)
    pe_sha = hashlib.sha256(pe_bytes).hexdigest()
    exe_name = "COZONE-Setup-win64-v1.0.8.exe"
    routes = {
        "/releases/download/v1.0.8/SHA256SUMS-win64.txt": (200, f"{pe_sha}  {exe_name}\n".encode("utf-8")),
        f"/releases/download/v1.0.8/{exe_name}": (200, pe_bytes),
    }
    older_info = _make_setup_info(version="1.0.8", current_version="1.0.9", asset_size=len(pe_bytes))

    with _LocalReleaseServer(routes) as srv:
        with pytest.raises(app_updater.AppUpdateError, match="降级"):
            app_updater.download_and_stage_release(
                older_info,
                staging_root=tmp_path / "downgrade_denied",
                fetcher=srv.fetcher,
                sys_platform="win32",
            )
        assert srv.requests_received == []

        staged = app_updater.download_and_stage_release(
            older_info,
            staging_root=tmp_path / "downgrade_allowed",
            fetcher=srv.fetcher,
            allow_downgrade=True,
            sys_platform="win32",
        )
        assert staged.is_file()
        assert staged.read_bytes() == pe_bytes
        assert app_updater._verified_setups.get(str(staged.resolve())) == pe_sha


def test_download_and_stage_release_rejects_missing_checksum_and_legacy_zip(tmp_path: Path) -> None:
    # Missing SHA256SUMS-win64.txt URL
    info_no_sums = _make_setup_info(version="1.0.9", current_version="1.0.8", include_sha256=False)
    with pytest.raises(app_updater.AppUpdateError, match="SHA256SUMS"):
        app_updater.download_and_stage_release(
            info_no_sums,
            staging_root=tmp_path / "no_sums",
            fetcher=lambda _u, **_k: b"",
            sys_platform="win32",
        )

    # Legacy Windows .zip asset MUST be rejected
    legacy_zip_info = _make_setup_info(
        version="1.0.9",
        current_version="1.0.8",
        full_asset_name="COZONE-win64-v1.0.9.zip",
        full_asset_url=f"{_OFFICIAL_BASE}/v1.0.9/COZONE-win64-v1.0.9.zip",
    )
    with pytest.raises(app_updater.AppUpdateError, match="Windows EXE|安装包"):
        app_updater.download_and_stage_release(
            legacy_zip_info,
            staging_root=tmp_path / "legacy_zip",
            fetcher=lambda _u, **_k: b"",
            sys_platform="win32",
        )


# ====================================================================== 4. planned_update_target & apply_staged_update


def test_planned_update_target_setup_default_and_backward_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_local = tmp_path / "LocalAppData"
    monkeypatch.delenv("OG_EXTERNAL_TEST_PROFILE", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setattr(app_updater.sys, "frozen", False, raising=False)

    # Setup mode default -> %LOCALAPPDATA%\Programs\COZONE
    setup_default = app_updater.planned_update_target("1.0.9", setup=True, sys_platform="win32")
    assert setup_default == {
        "mode": "setup",
        "target_dir": str(fake_local / "Programs" / "COZONE"),
        "target_exe": str(fake_local / "Programs" / "COZONE" / "COZONE.exe"),
    }

    # Setup mode with custom install_dir override
    custom = tmp_path / "CustomApps" / "COZONE"
    setup_custom = app_updater.planned_update_target(
        "1.0.9", setup=True, install_dir=custom, sys_platform="win32"
    )
    assert setup_custom == {
        "mode": "setup",
        "target_dir": str(custom.resolve()),
        "target_exe": str(custom.resolve() / "COZONE.exe"),
    }

    # Setup mode preserves custom/portable install dir, migrates legacy COZONE-v* dir to fixed Programs\COZONE
    portable_exe = tmp_path / "Portable" / "COZONE" / "COZONE.exe"
    portable_exe.parent.mkdir(parents=True)
    portable_exe.write_bytes(b"MZ")
    assert app_updater.planned_update_target(
        "1.0.9", current_exe=portable_exe, setup=True, sys_platform="win32"
    ) == {
        "mode": "setup",
        "target_dir": str(portable_exe.resolve().parent),
        "target_exe": str(portable_exe.resolve().parent / "COZONE.exe"),
    }

    legacy_exe = fake_local / "Programs" / "COZONE-v1.0.6" / "COZONE" / "COZONE.exe"
    legacy_exe.parent.mkdir(parents=True)
    legacy_exe.write_bytes(b"MZ")
    assert app_updater.planned_update_target(
        "1.0.9", current_exe=legacy_exe, setup=True, sys_platform="win32"
    ) == {
        "mode": "setup",
        "target_dir": str(fake_local / "Programs" / "COZONE"),
        "target_exe": str(fake_local / "Programs" / "COZONE" / "COZONE.exe"),
    }

    # Legacy setup=False stays backward compatible
    legacy_std = app_updater.planned_update_target("1.0.9", current_exe=None, sys_platform="win32")
    assert legacy_std["mode"] == "standard"
    assert legacy_std["target_dir"] == str(fake_local / "Programs" / "COZONE-v1.0.9" / "COZONE")

    mac = app_updater.planned_update_target("1.0.9", current_exe=None, sys_platform="darwin")
    assert mac == {
        "mode": "macos",
        "target_dir": "/Applications/COZONE.app",
        "target_exe": "/Applications/COZONE.app",
    }


def test_apply_staged_update_inno_setup_flags_shortcut_variants_and_detached_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_updater._verified_setups.clear()
    fake_local = tmp_path / "LocalAppData"
    monkeypatch.delenv("OG_EXTERNAL_TEST_PROFILE", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setattr(app_updater.sys, "frozen", False, raising=False)

    pe_bytes = app_updater.make_minimal_pe_bytes(b"VERIFIED-SETUP-V109")
    pe_sha = hashlib.sha256(pe_bytes).hexdigest()
    exe_name = "COZONE-Setup-win64-v1.0.9.exe"
    routes = {
        "/releases/download/v1.0.9/SHA256SUMS-win64.txt": (200, f"{pe_sha}  {exe_name}\n".encode("utf-8")),
        f"/releases/download/v1.0.9/{exe_name}": (200, pe_bytes),
    }
    info = _make_setup_info(version="1.0.9", current_version="1.0.8", asset_size=len(pe_bytes))

    with _LocalReleaseServer(routes) as srv:
        staged_exe = app_updater.download_and_stage_release(
            info,
            staging_root=tmp_path / "staging",
            fetcher=srv.fetcher,
            sys_platform="win32",
        )

    expected_dir = fake_local / "Programs" / "COZONE"

    # Case 1: create_shortcut=True with injectable launcher
    launched_calls: list[tuple[list[str], dict]] = []

    def fake_launcher(cmd: list[str], **kw):
        launched_calls.append((list(cmd), dict(kw)))
        return None

    res_yes = app_updater.apply_staged_update(
        staged_exe,
        version="1.0.9",
        create_shortcut=True,
        launcher=fake_launcher,
        sys_platform="win32",
    )
    expected_argv_yes = [
        str(staged_exe.resolve()),
        "/CURRENTUSER",
        "/SILENT",
        "/SP-",
        "/NOCANCEL",
        "/CLOSEAPPLICATIONS",
        "/UPDATE",
        f"/WAITPID={os.getpid()}",
        f"/DIR={expected_dir}",
        "/TASKS=desktopicon",
    ]
    assert res_yes["mode"] == "windows_setup"
    assert res_yes["launched"] is True
    assert res_yes["should_exit"] is True
    assert res_yes["create_shortcut"] is True
    assert res_yes["sha256"] == pe_sha
    assert res_yes["argv"] == expected_argv_yes
    assert len(launched_calls) == 1
    assert launched_calls[0][0] == expected_argv_yes
    if os.name == "nt":
        flags = launched_calls[0][1]["creationflags"]
        assert flags & app_updater._DETACHED_PROCESS
        assert flags & app_updater._CREATE_NEW_PROCESS_GROUP

    # Case 2: create_shortcut=False + explicit pid + custom install_dir via monkeypatched subprocess.Popen
    popen_calls: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(
        app_updater.subprocess,
        "Popen",
        lambda cmd, **kw: popen_calls.append((list(cmd), dict(kw))),
    )
    custom_dir = tmp_path / "MyInstall" / "COZONE"
    res_no = app_updater.apply_staged_update(
        staged_exe,
        version="1.0.9",
        pid=424242,
        create_shortcut=False,
        install_dir=custom_dir,
        sys_platform="win32",
    )
    expected_argv_no = [
        str(staged_exe.resolve()),
        "/CURRENTUSER",
        "/SILENT",
        "/SP-",
        "/NOCANCEL",
        "/CLOSEAPPLICATIONS",
        "/UPDATE",
        "/WAITPID=424242",
        f"/DIR={custom_dir.resolve()}",
        "/MERGETASKS=!desktopicon",
    ]
    assert res_no["launched"] is True
    assert res_no["should_exit"] is True
    assert res_no["create_shortcut"] is False
    assert res_no["argv"] == expected_argv_no
    assert len(popen_calls) == 1
    assert popen_calls[0][0] == expected_argv_no

    # Case 3: dry_run=True never invokes launcher
    dry_calls: list[list[str]] = []
    res_dry = app_updater.apply_staged_update(
        staged_exe,
        version="1.0.9",
        dry_run=True,
        launcher=lambda cmd: dry_calls.append(cmd),
        sys_platform="win32",
    )
    assert res_dry["launched"] is False
    assert res_dry["should_exit"] is False
    assert dry_calls == []


def test_apply_staged_update_blocks_toctou_tamper_and_unverified_exe(tmp_path: Path) -> None:
    app_updater._verified_setups.clear()
    pe_bytes = app_updater.make_minimal_pe_bytes(b"ORIGINAL-CLEAN-SETUP")
    pe_sha = hashlib.sha256(pe_bytes).hexdigest()
    exe_name = "COZONE-Setup-win64-v1.0.9.exe"
    routes = {
        "/releases/download/v1.0.9/SHA256SUMS-win64.txt": (200, f"{pe_sha}  {exe_name}\n".encode("utf-8")),
        f"/releases/download/v1.0.9/{exe_name}": (200, pe_bytes),
    }
    info = _make_setup_info(version="1.0.9", current_version="1.0.8", asset_size=len(pe_bytes))

    with _LocalReleaseServer(routes) as srv:
        staged_exe = app_updater.download_and_stage_release(
            info,
            staging_root=tmp_path / "toctou_stage",
            fetcher=srv.fetcher,
            sys_platform="win32",
        )

    launched: list[list[str]] = []

    def forbid_launch(cmd: list[str], **_kw) -> None:
        launched.append(cmd)

    # 1) TOCTOU tamper: overwrite with different valid PE bytes between stage and apply
    staged_exe.write_bytes(app_updater.make_minimal_pe_bytes(b"TAMPERED-EVIL-SETUP!"))
    with pytest.raises(app_updater.AppUpdateError, match="SHA-256|篡改"):
        app_updater.apply_staged_update(
            staged_exe,
            version="1.0.9",
            launcher=forbid_launch,
            sys_platform="win32",
        )
    assert launched == []

    # 2) TOCTOU tamper: overwrite with non-PE garbage
    staged_exe.write_bytes(b"<html>corrupted</html>" + b"0" * 100)
    with pytest.raises(app_updater.AppUpdateError, match="PE"):
        app_updater.apply_staged_update(
            staged_exe,
            version="1.0.9",
            launcher=forbid_launch,
            sys_platform="win32",
        )
    assert launched == []

    # 3) Deleted before launch
    staged_exe.unlink()
    with pytest.raises(app_updater.AppUpdateError, match="不存在"):
        app_updater.apply_staged_update(
            staged_exe,
            version="1.0.9",
            launcher=forbid_launch,
            sys_platform="win32",
        )
    assert launched == []

    # 4) Unregistered .exe without explicit expected_sha256 MUST be rejected
    rogue = tmp_path / "COZONE-Setup-win64-v1.0.9.exe"
    rogue.write_bytes(app_updater.make_minimal_pe_bytes(b"ROGUE-UNVERIFIED"))
    with pytest.raises(app_updater.AppUpdateError, match="未经当前进程校验"):
        app_updater.apply_staged_update(
            rogue,
            version="1.0.9",
            launcher=forbid_launch,
            sys_platform="win32",
        )
    assert launched == []

    # 5) Explicit expected_sha256 works when matching, rejects on tamper
    rogue_sha = hashlib.sha256(rogue.read_bytes()).hexdigest()
    ok = app_updater.apply_staged_update(
        rogue,
        version="1.0.9",
        expected_sha256=rogue_sha,
        launcher=forbid_launch,
        sys_platform="win32",
    )
    assert ok["launched"] is True and len(launched) == 1

    rogue.write_bytes(app_updater.make_minimal_pe_bytes(b"ROGUE-MUTATED"))
    with pytest.raises(app_updater.AppUpdateError, match="SHA-256|篡改"):
        app_updater.apply_staged_update(
            rogue,
            version="1.0.9",
            expected_sha256=rogue_sha,
            launcher=forbid_launch,
            sys_platform="win32",
        )
    assert len(launched) == 1


# ====================================================================== 5. Transactional Swap Rollback & Staging Cleanup


def test_transactional_swap_rollback_and_aggregation_sources_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_appdata = tmp_path / "isolated_appdata"
    (fake_appdata / "COZONE").mkdir(parents=True)
    appdata_sentinel = fake_appdata / "COZONE" / "settings.json"
    appdata_sentinel.write_text('{"theme":"obsidian"}', encoding="utf-8")
    monkeypatch.setenv("APPDATA", str(fake_appdata))

    install_dir = tmp_path / "Programs" / "COZONE"
    install_dir.mkdir(parents=True)
    (install_dir / "COZONE.exe").write_bytes(app_updater.make_minimal_pe_bytes(b"V108"))
    locked_dll = install_dir / "Qt6Core.dll"
    locked_dll.write_bytes(b"DLL-V108")
    custom_agg = json.dumps({"schema": 1, "sources": [{"id": "user-feed"}]}, ensure_ascii=False).encode("utf-8")
    (install_dir / "aggregation_sources.json").write_bytes(custom_agg)

    staged_dir = tmp_path / "staged" / "COZONE"
    staged_dir.mkdir(parents=True)
    (staged_dir / "COZONE.exe").write_bytes(app_updater.make_minimal_pe_bytes(b"V109"))
    (staged_dir / "Qt6Core.dll").write_bytes(b"DLL-V109")

    # 1) Exclusive Win32 file lock blocks swap without corrupting prior version
    if os.name == "nt":
        handle = _open_exclusive_win32(locked_dll)
        try:
            with pytest.raises(app_updater.AppUpdateError):
                app_updater.transactional_swap_install_dir(
                    staged_dir, install_dir, timestamp="20261213001001"
                )
        finally:
            _close_win32_handle(handle)
        assert locked_dll.read_bytes() == b"DLL-V108"
        assert (install_dir / "aggregation_sources.json").read_bytes() == custom_agg

    # 2) Mid-swap failure automatically rolls back .rollback-<ts> intact
    def _boom(_deployed: Path) -> None:
        raise PermissionError("simulated mid-swap failure")

    with pytest.raises(app_updater.AppUpdateError, match="回滚"):
        app_updater.transactional_swap_install_dir(
            staged_dir, install_dir, timestamp="20261213001002", post_deploy_hook=_boom
        )
    assert (install_dir / "COZONE.exe").read_bytes() == app_updater.make_minimal_pe_bytes(b"V108")
    assert (install_dir / "aggregation_sources.json").read_bytes() == custom_agg
    assert not list(install_dir.parent.glob("COZONE.rollback-*"))

    # 3) Clean swap commits new binaries while preserving aggregation_sources.json & untouched APPDATA
    res = app_updater.transactional_swap_install_dir(staged_dir, install_dir, timestamp="20261213001003")
    assert res["rolled_back"] is False
    assert "aggregation_sources.json" in res["preserved_files"]
    assert (install_dir / "COZONE.exe").read_bytes() == app_updater.make_minimal_pe_bytes(b"V109")
    assert (install_dir / "aggregation_sources.json").read_bytes() == custom_agg
    assert not list(install_dir.parent.glob("COZONE.rollback-*"))
    assert appdata_sentinel.read_text(encoding="utf-8") == '{"theme":"obsidian"}'


def test_cleanup_staging_leftovers_removes_old_setups_parts_and_prunes_registry(tmp_path: Path) -> None:
    app_updater._verified_setups.clear()
    root = tmp_path / "app_update"
    old_setup = root / "v1.0.8" / "COZONE-Setup-win64-v1.0.8.exe"
    old_setup.parent.mkdir(parents=True)
    old_setup.write_bytes(app_updater.make_minimal_pe_bytes(b"OLD-SETUP"))
    app_updater._record_verified_setup(old_setup, hashlib.sha256(old_setup.read_bytes()).hexdigest())

    running_dir = root / "v1.0.9" / "extracted" / "COZONE"
    running_dir.mkdir(parents=True)
    running_exe = running_dir / "COZONE.exe"
    running_exe.write_bytes(app_updater.make_minimal_pe_bytes(b"RUNNING"))

    stray_ps1 = root / "apply_update_v1.0.8.ps1"
    stray_ps1.write_text("# old helper", encoding="utf-8")
    stray_part = root / "COZONE-Setup-win64-v1.0.8.exe.part"
    stray_part.write_bytes(b"partial")
    unrelated = root / "keep_me.txt"
    unrelated.write_text("keep", encoding="utf-8")

    removed = app_updater.cleanup_staging_leftovers(root, keep_exe=running_exe)
    assert removed == 3
    assert not (root / "v1.0.8").exists()
    assert not stray_ps1.exists()
    assert not stray_part.exists()
    assert running_exe.is_file()
    assert unrelated.is_file()
    assert str(old_setup.resolve()) not in app_updater._verified_setups
