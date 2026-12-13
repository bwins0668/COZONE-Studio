"""COZONE Studio v1.1.0 S03 offline regression suite:
- Windows Setup EXE (.zip permanently retired) + COZONE.iss CloseApplications=force / RestartApplications=no
- HTTP Range (.part) 206 Partial Content breakpoint resume, 200 / ETag / Content-Length fallback truncation,
  and full-file SHA-256 + PE MZ/PE\\0\\0 tamper rejection
- Pre-update zero-handle drain hooks (FIFO order, exception isolation, bounded timeout, SQLite WAL release)
- AppUpdateDialog zero hardcoded Hex colors, 4-theme dynamic studio_theme tokens (WCAG >= 4.5:1),
  breakpoint resume progress copy, and SHA-256 verified badge
"""
from __future__ import annotations

import ast
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest
import requests

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import app_updater
from cozone.gui import qthreads as QT
from cozone.gui.studio import app_update_dialog
from cozone.gui.studio.app_update_dialog import AppUpdateDialog, _contrast_ratio
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tests import qt_helpers

REPO_ROOT = Path(__file__).resolve().parent.parent
DIALOG_PATH = REPO_ROOT / "cozone" / "gui" / "studio" / "app_update_dialog.py"
UPDATER_PATH = REPO_ROOT / "cozone" / "core" / "app_updater.py"
ISS_PATH = REPO_ROOT / "tools" / "COZONE.iss"
_OFFICIAL_BASE = f"https://github.com/{app_updater.GITHUB_REPO}/releases/download"
_HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")


@pytest.fixture(scope="module")
def qapp(request) -> QApplication:
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def _isolated_updater_state():
    app_updater.clear_pre_update_drain_hooks()
    app_updater._verified_setups.clear()
    yield
    app_updater.clear_pre_update_drain_hooks()
    app_updater._verified_setups.clear()


def _fake_host() -> SimpleNamespace:
    return SimpleNamespace(s=SimpleNamespace(proxy_for=lambda _n: "", proxy=""))


def _make_setup_info(
    *,
    version: str = "1.1.0",
    current_version: str = "1.0.9",
    asset_size: int = 540 * 1024 * 1024,
    expected_sha256: str = "",
    asset_name: str | None = None,
    include_sha256: bool = True,
) -> app_updater.AppReleaseInfo:
    tag = f"v{version}"
    name = asset_name if asset_name is not None else f"COZONE-Setup-win64-{tag}.exe"
    return app_updater.AppReleaseInfo(
        version=version,
        tag_name=tag,
        html_url=f"https://github.com/{app_updater.GITHUB_REPO}/releases/tag/{tag}",
        body="",
        published_at="2026-12-14T00:00:00Z",
        full_asset_url=f"{_OFFICIAL_BASE}/{tag}/{name}" if name else "",
        full_asset_name=name,
        full_asset_size=asset_size,
        lite_asset_url="",
        lite_asset_name="",
        lite_asset_size=0,
        sha256_url=f"{_OFFICIAL_BASE}/{tag}/SHA256SUMS-win64.txt" if include_sha256 else "",
        update_available=app_updater.is_newer_version(version, current_version),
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


class _RangeReleaseServer:
    """Loopback HTTP/1.1 server supporting 206 Partial Content, 200 fallback, ETag rotation, and mid-stream drops."""

    def __init__(self, routes: dict[str, bytes], *, etag: str = '"s03-etag-v1"') -> None:
        self.routes = dict(routes)
        self.etag = etag
        self.mode = "206"  # '206' | '200_ignore_range' | '206_bad_cl' | 'drop_first_exe'
        self.drop_after_bytes = 0
        self.exe_get_count = 0
        self.request_log: list[tuple[str, str]] = []
        self.bytes_served_per_exe_req: list[int] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:  # noqa: N802
                range_hdr = str(self.headers.get("Range") or "").strip()
                outer.request_log.append((self.path, range_hdr))
                payload = outer.routes.get(self.path)
                if payload is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "9")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(b"Not Found")
                    return

                is_exe = self.path.endswith(".exe")
                if is_exe:
                    outer.exe_get_count += 1

                # Simulate mid-stream TCP drop on the first EXE download attempt
                if is_exe and outer.mode == "drop_first_exe" and outer.exe_get_count == 1:
                    cut = max(1, min(len(payload) - 1, int(outer.drop_after_bytes or len(payload) // 2)))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    if outer.etag:
                        self.send_header("ETag", outer.etag)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(payload[:cut])
                    self.wfile.flush()
                    outer.bytes_served_per_exe_req.append(cut)
                    self.close_connection = True
                    return

                m_range = re.match(r"^bytes=(\d+)-$", range_hdr)
                if is_exe and m_range and outer.mode != "200_ignore_range":
                    offset = int(m_range.group(1))
                    if offset >= len(payload):
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{len(payload)}")
                        self.send_header("Content-Length", "0")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        outer.bytes_served_per_exe_req.append(0)
                        return

                    tail = payload[offset:]
                    if outer.mode == "206_bad_cl":
                        # Deliberately send mismatched Content-Length / Content-Range on 206
                        bogus_tail = tail[: max(1, len(tail) // 2)]
                        self.send_response(206)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header(
                            "Content-Range",
                            f"bytes {offset}-{offset + len(bogus_tail) - 1}/{len(payload) + 999}",
                        )
                        self.send_header("Content-Length", str(len(bogus_tail)))
                        if outer.etag:
                            self.send_header("ETag", outer.etag)
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(bogus_tail)
                        self.wfile.flush()
                        outer.bytes_served_per_exe_req.append(len(bogus_tail))
                        return

                    self.send_response(206)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Range", f"bytes {offset}-{len(payload) - 1}/{len(payload)}")
                    self.send_header("Content-Length", str(len(tail)))
                    if outer.etag:
                        self.send_header("ETag", outer.etag)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(tail)
                    self.wfile.flush()
                    outer.bytes_served_per_exe_req.append(len(tail))
                    return

                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(payload)))
                if is_exe and outer.etag:
                    self.send_header("ETag", outer.etag)
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()
                if is_exe:
                    outer.bytes_served_per_exe_req.append(len(payload))

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self) -> "_RangeReleaseServer":
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3.0)

    def fetcher(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        stream: bool = False,
        timeout: float = 15.0,
        **_kw,
    ):
        prefix = f"https://github.com/{app_updater.GITHUB_REPO}"
        assert url.startswith(prefix), f"Unexpected upstream URL: {url}"
        rel_path = url[len(prefix) :]
        return requests.get(
            f"http://127.0.0.1:{self.port}{rel_path}",
            headers=headers,
            stream=stream,
            timeout=timeout,
        )


# ====================================================================== 1. ZIP Retirement & COZONE.iss Contract


def test_windows_zip_retirement_and_inno_iss_hardening_contract() -> None:
    raw_iss = ISS_PATH.read_bytes()
    assert raw_iss.startswith(b"\xef\xbb\xbf"), "tools/COZONE.iss must retain UTF-8 BOM"
    assert not raw_iss.startswith(b"\xef\xbb\xbf\xef\xbb\xbf"), "tools/COZONE.iss must not double BOM"
    iss_text = raw_iss.decode("utf-8-sig")
    assert re.search(r"(?m)^CloseApplications=force\s*$", iss_text)
    assert re.search(r"(?m)^RestartApplications=no\s*$", iss_text)

    for py_path in (UPDATER_PATH, DIALOG_PATH):
        raw_py = py_path.read_bytes()
        assert not raw_py.startswith(b"\xef\xbb\xbf"), f"{py_path.name} must not have BOM"
        assert b"\r\n" not in raw_py, f"{py_path.name} must use pure LF"

    ver = "1.1.0"
    base = f"{_OFFICIAL_BASE}/v{ver}"
    assets = [
        {"name": f"COZONE-win64-v{ver}.zip", "size": 1000, "browser_download_url": f"{base}/COZONE-win64-v{ver}.zip"},
        {"name": f"COZONE-Setup-win64-v{ver}.exe", "size": 2000, "browser_download_url": f"{base}/COZONE-Setup-win64-v{ver}.exe"},
        {"name": "SHA256SUMS-win64.txt", "size": 96, "browser_download_url": f"{base}/SHA256SUMS-win64.txt"},
    ]
    picked = app_updater.select_release_asset(assets, "full", sys_platform="win32")
    assert picked is not None and picked["name"] == f"COZONE-Setup-win64-v{ver}.exe"
    assert app_updater.select_release_asset(assets[:1], "full", sys_platform="win32") is None


# ====================================================================== 2. HTTP 206 Range Resume & 200/Mismatch Fallback


def test_http_206_range_resume_from_interrupted_part_and_full_pe_sha256_verify(tmp_path: Path) -> None:
    pe_bytes = app_updater.make_minimal_pe_bytes(os.urandom(512 * 1024))
    pe_sha = hashlib.sha256(pe_bytes).hexdigest()
    exe_name = "COZONE-Setup-win64-v1.1.0.exe"
    sums_bytes = f"{pe_sha}  {exe_name}\n".encode("utf-8")
    routes = {
        "/releases/download/v1.1.0/SHA256SUMS-win64.txt": sums_bytes,
        f"/releases/download/v1.1.0/{exe_name}": pe_bytes,
    }
    info = _make_setup_info(version="1.1.0", current_version="1.0.9", asset_size=len(pe_bytes), expected_sha256=pe_sha)
    stage_root = tmp_path / "range_206"
    cut_offset = 200 * 1024

    with _RangeReleaseServer(routes, etag='"release-110-sha"') as srv:
        srv.mode = "drop_first_exe"
        srv.drop_after_bytes = cut_offset

        # Attempt 1 drops mid-download; .part must be preserved on disk with cut_offset bytes
        with pytest.raises(app_updater.AppUpdateError):
            app_updater.download_and_stage_release(
                info,
                staging_root=stage_root,
                fetcher=srv.fetcher,
                sys_platform="win32",
            )

        part_file = stage_root / "v1.1.0" / f"{exe_name}.part"
        final_file = stage_root / "v1.1.0" / exe_name
        assert part_file.is_file()
        committed_offset = part_file.stat().st_size
        assert 0 < committed_offset <= cut_offset
        assert part_file.read_bytes() == pe_bytes[:committed_offset]
        assert not final_file.exists()
        assert app_updater.inspect_partial_download(info, stage_root) == committed_offset

        # Attempt 2 automatically sends Range: bytes=<committed_offset>- and receives 206 Partial Content
        srv.mode = "206"
        resumed_events: list[tuple[int, int]] = []
        progress_msgs: list[str] = []

        staged = app_updater.download_and_stage_release(
            info,
            staging_root=stage_root,
            fetcher=srv.fetcher,
            progress_cb=lambda _pct, msg, _done, _tot: progress_msgs.append(msg),
            resume_cb=lambda off, tot: resumed_events.append((off, tot)),
            sys_platform="win32",
        )

    assert staged == final_file
    assert staged.is_file()
    assert staged.read_bytes() == pe_bytes
    assert not part_file.exists()
    assert list(stage_root.rglob("*.part*")) == []
    assert resumed_events == [(committed_offset, len(pe_bytes))]
    assert any("续传" in m for m in progress_msgs)
    assert srv.bytes_served_per_exe_req == [cut_offset, len(pe_bytes) - committed_offset]
    assert any(hdr == f"bytes={committed_offset}-" for path, hdr in srv.request_log if path.endswith(".exe"))
    assert app_updater._lookup_verified_setup(staged) == pe_sha


def test_http_200_fallback_and_etag_or_content_length_mismatch_safe_truncate(tmp_path: Path) -> None:
    pe_bytes = app_updater.make_minimal_pe_bytes(b"CLEAN-SETUP-110-PAYLOAD-" * 8192)
    pe_sha = hashlib.sha256(pe_bytes).hexdigest()
    exe_name = "COZONE-Setup-win64-v1.1.0.exe"
    sums_bytes = f"{pe_sha}  {exe_name}\n".encode("utf-8")
    routes = {
        "/releases/download/v1.1.0/SHA256SUMS-win64.txt": sums_bytes,
        f"/releases/download/v1.1.0/{exe_name}": pe_bytes,
    }
    info = _make_setup_info(version="1.1.0", current_version="1.0.9", asset_size=len(pe_bytes), expected_sha256=pe_sha)

    # Case A: Server ignores Range and responds 200 OK -> corrupt/stale .part is truncated and cleanly replaced
    root_200 = tmp_path / "fallback_200"
    part_200 = root_200 / "v1.1.0" / f"{exe_name}.part"
    part_200.parent.mkdir(parents=True, exist_ok=True)
    part_200.write_bytes(b"CORRUPT-STALE-PREFIX-" * 2048)

    with _RangeReleaseServer(routes) as srv_200:
        srv_200.mode = "200_ignore_range"
        resumed_200: list[tuple[int, int]] = []
        staged_200 = app_updater.download_and_stage_release(
            info,
            staging_root=root_200,
            fetcher=srv_200.fetcher,
            resume_cb=lambda o, t: resumed_200.append((o, t)),
            sys_platform="win32",
        )
    assert resumed_200 == []
    assert staged_200.read_bytes() == pe_bytes
    assert list(root_200.rglob("*.part*")) == []
    assert any(hdr.startswith("bytes=") for p, hdr in srv_200.request_log if p.endswith(".exe"))

    # Case B: Server returns 206 with rotated/mismatched ETag -> truncates .part and re-downloads full file
    root_etag = tmp_path / "fallback_etag"
    with _RangeReleaseServer(routes, etag='"etag-old"') as srv_etag:
        srv_etag.mode = "drop_first_exe"
        srv_etag.drop_after_bytes = 64 * 1024
        with pytest.raises(app_updater.AppUpdateError):
            app_updater.download_and_stage_release(
                info, staging_root=root_etag, fetcher=srv_etag.fetcher, sys_platform="win32"
            )
        assert (root_etag / "v1.1.0" / f"{exe_name}.part").is_file()

        srv_etag.etag = '"etag-rotated-new"'
        srv_etag.mode = "206"
        staged_etag = app_updater.download_and_stage_release(
            info, staging_root=root_etag, fetcher=srv_etag.fetcher, sys_platform="win32"
        )
    assert staged_etag.read_bytes() == pe_bytes
    assert list(root_etag.rglob("*.part*")) == []

    # Case C: Server returns 206 with mismatched Content-Length / Content-Range -> truncates .part and falls back
    root_cl = tmp_path / "fallback_bad_cl"
    part_cl = root_cl / "v1.1.0" / f"{exe_name}.part"
    part_cl.parent.mkdir(parents=True, exist_ok=True)
    part_cl.write_bytes(pe_bytes[: 48 * 1024])

    with _RangeReleaseServer(routes) as srv_cl:
        srv_cl.mode = "206_bad_cl"
        staged_cl = app_updater.download_and_stage_release(
            info, staging_root=root_cl, fetcher=srv_cl.fetcher, sys_platform="win32"
        )
    assert staged_cl.read_bytes() == pe_bytes
    assert list(root_cl.rglob("*.part*")) == []
    exe_reqs_cl = [hdr for p, hdr in srv_cl.request_log if p.endswith(".exe")]
    assert len(exe_reqs_cl) == 2 and exe_reqs_cl[0].startswith("bytes=") and exe_reqs_cl[1] == ""


def test_range_resume_sha256_tamper_and_invalid_pe_rejected_and_part_cleaned(tmp_path: Path) -> None:
    good_pe = app_updater.make_minimal_pe_bytes(b"AUTHENTIC-V110-" * 4096)
    good_sha = hashlib.sha256(good_pe).hexdigest()
    exe_name = "COZONE-Setup-win64-v1.1.0.exe"

    # A) Poisoned .part prefix + valid 206 tail -> full SHA-256 mismatch -> rejected & .part deleted
    root_tamper = tmp_path / "range_tamper"
    part_tamper = root_tamper / "v1.1.0" / f"{exe_name}.part"
    part_tamper.parent.mkdir(parents=True, exist_ok=True)
    poisoned_prefix = bytearray(good_pe[: 16 * 1024])
    poisoned_prefix[-1] ^= 0xFF
    part_tamper.write_bytes(bytes(poisoned_prefix))

    routes_tamper = {
        "/releases/download/v1.1.0/SHA256SUMS-win64.txt": f"{good_sha}  {exe_name}\n".encode("utf-8"),
        f"/releases/download/v1.1.0/{exe_name}": good_pe,
    }
    info_tamper = _make_setup_info(version="1.1.0", current_version="1.0.9", asset_size=len(good_pe))

    with _RangeReleaseServer(routes_tamper) as srv:
        with pytest.raises(app_updater.AppUpdateError, match="SHA-256"):
            app_updater.download_and_stage_release(
                info_tamper, staging_root=root_tamper, fetcher=srv.fetcher, sys_platform="win32"
            )
    assert list(root_tamper.rglob("*.part*")) == []
    assert list(root_tamper.rglob("*.exe")) == []
    assert app_updater._verified_setups == {}

    # B) Non-PE file resumed via 206 whose SHA-256 matches manifest -> rejected by PE header check & .part deleted
    non_pe = b"NOT-AN-MZ-EXECUTABLE-" * 4096
    non_pe_sha = hashlib.sha256(non_pe).hexdigest()
    root_non_pe = tmp_path / "range_non_pe"
    part_non_pe = root_non_pe / "v1.1.0" / f"{exe_name}.part"
    part_non_pe.parent.mkdir(parents=True, exist_ok=True)
    part_non_pe.write_bytes(non_pe[: 12 * 1024])

    routes_non_pe = {
        "/releases/download/v1.1.0/SHA256SUMS-win64.txt": f"{non_pe_sha}  {exe_name}\n".encode("utf-8"),
        f"/releases/download/v1.1.0/{exe_name}": non_pe,
    }
    info_non_pe = _make_setup_info(version="1.1.0", current_version="1.0.9", asset_size=len(non_pe))
    with _RangeReleaseServer(routes_non_pe) as srv_bad_pe:
        with pytest.raises(app_updater.AppUpdateError, match="PE|MZ"):
            app_updater.download_and_stage_release(
                info_non_pe, staging_root=root_non_pe, fetcher=srv_bad_pe.fetcher, sys_platform="win32"
            )
    assert list(root_non_pe.rglob("*.part*")) == []
    assert list(root_non_pe.rglob("*.exe")) == []


# ====================================================================== 3. Pre-Update Drain Hooks


def test_pre_update_drain_hooks_fifo_order_exception_isolation_timeout_and_sqlite_wal_release(
    tmp_path: Path,
) -> None:
    pe_bytes = app_updater.make_minimal_pe_bytes(b"SETUP-EXE-HANDOFF-110")
    pe_sha = hashlib.sha256(pe_bytes).hexdigest()
    staged_exe = tmp_path / "v1.1.0" / "COZONE-Setup-win64-v1.1.0.exe"
    staged_exe.parent.mkdir(parents=True, exist_ok=True)
    staged_exe.write_bytes(pe_bytes)
    app_updater._record_verified_setup(staged_exe, pe_sha)

    # Create a real SQLite WAL database with uncommitted WAL journal frames to verify drain hook closure
    wal_db_path = tmp_path / "state_wal.db"
    conn = sqlite3.connect(str(wal_db_path), check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY, state TEXT);")
    conn.execute("INSERT INTO tasks (state) VALUES ('active');")
    conn.commit()
    db_closed = [False]

    events: list[str] = []

    def drain_player() -> None:
        events.append("1_close_standalone_player")

    def drain_webengine_boom() -> None:
        events.append("2_shutdown_webengine_raises")
        raise RuntimeError("simulated QtWebEngineProcess teardown error")

    def drain_subprocesses() -> None:
        events.append("3_terminate_ffmpeg_and_proxy")

    def drain_sqlite_wal() -> None:
        events.append("4_checkpoint_and_close_sqlite_wal")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.close()
        db_closed[0] = True

    unreg1 = app_updater.register_pre_update_drain_hook(drain_player)
    app_updater.register_pre_update_drain_hook(drain_player)  # duplicate registration is idempotent
    app_updater.register_pre_update_drain_hook(drain_webengine_boom)
    app_updater.register_pre_update_drain_hook(drain_subprocesses)
    app_updater.register_pre_update_drain_hook(drain_sqlite_wal)

    # 1) dry_run=True must NOT trigger drain hooks
    dry_res = app_updater.apply_staged_update(
        staged_exe,
        version="1.1.0",
        dry_run=True,
        install_dir=tmp_path / "Programs" / "COZONE",
        sys_platform="win32",
    )
    assert dry_res["launched"] is False
    assert events == []
    assert db_closed[0] is False

    # 2) TOCTOU tamper failure must reject BEFORE running drain hooks
    tampered_exe = tmp_path / "v1.1.0" / "COZONE-Setup-win64-v1.1.0-bad.exe"
    tampered_exe.write_bytes(pe_bytes)
    app_updater._record_verified_setup(tampered_exe, pe_sha)
    tampered_exe.write_bytes(app_updater.make_minimal_pe_bytes(b"TAMPERED-BEFORE-LAUNCH"))
    with pytest.raises(app_updater.AppUpdateError, match="SHA-256|篡改"):
        app_updater.apply_staged_update(
            tampered_exe,
            version="1.1.0",
            install_dir=tmp_path / "Programs" / "COZONE",
            launcher=lambda cmd, **_kw: events.append("unexpected_launch"),
            sys_platform="win32",
        )
    assert events == []
    assert db_closed[0] is False

    # 3) Real handoff runs all 4 hooks in exact FIFO order BEFORE launcher spawns Setup.exe, isolating hook #2 error
    def fake_launcher(cmd: list[str], **_kw) -> None:
        assert db_closed[0] is True, "SQLite WAL handle must be closed before Setup.exe spawns"
        events.append(f"5_launch_setup:{Path(cmd[0]).name}")

    live_res = app_updater.apply_staged_update(
        staged_exe,
        version="1.1.0",
        install_dir=tmp_path / "Programs" / "COZONE",
        launcher=fake_launcher,
        sys_platform="win32",
    )
    assert live_res["launched"] is True
    assert events == [
        "1_close_standalone_player",
        "2_shutdown_webengine_raises",
        "3_terminate_ffmpeg_and_proxy",
        "4_checkpoint_and_close_sqlite_wal",
        "5_launch_setup:COZONE-Setup-win64-v1.1.0.exe",
    ]
    drain_summary = live_res["drain"]
    assert drain_summary is not None
    assert drain_summary["total"] == 4
    assert drain_summary["ran"] == 4
    assert drain_summary["succeeded"] == 3
    assert drain_summary["failed"] == 1
    assert drain_summary["timed_out"] == 0
    assert any("QtWebEngineProcess" in err for err in drain_summary["errors"])

    # Unregistering works cleanly and bounded timeout prevents hung hooks from blocking handoff
    unreg1()
    app_updater.clear_pre_update_drain_hooks()
    block_evt = threading.Event()
    after_slow_called = [False]
    app_updater.register_pre_update_drain_hook(lambda: block_evt.wait(5.0))
    app_updater.register_pre_update_drain_hook(lambda: after_slow_called.__setitem__(0, True))

    t0 = time.monotonic()
    timeout_report = app_updater.run_pre_update_drain_hooks(timeout_s=0.2)
    elapsed = time.monotonic() - t0
    block_evt.set()
    assert elapsed < 1.2
    assert timeout_report["timed_out"] >= 1


# ====================================================================== 4. Dialog Zero-Hex, 4-Theme Contrast & Screenshots


def test_app_update_dialog_zero_hex_four_themes_contrast_resume_ui_and_screenshots(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) Static zero-hex, AST FnWorker naming & tooltip <= 20 char audit on app_update_dialog.py
    src = DIALOG_PATH.read_text(encoding="utf-8")
    assert _HEX_COLOR_RE.findall(src) == [], f"Hardcoded hex colors remain in app_update_dialog.py: {_HEX_COLOR_RE.findall(src)}"

    tree = ast.parse(src, filename="cozone/gui/studio/app_update_dialog.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            fn = node.value.func
            fn_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
            if fn_name == "FnWorker":
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        assert tgt.id != "worker", "FnWorker local variable must never be named 'worker'"

    orig_theme = studio_theme.name
    # Use a clean, user-agnostic target path so screenshots never embed pytest temp usernames
    clean_install_dir = Path("D:/Programs/COZONE") if os.name == "nt" else Path("/Applications/COZONE.app")
    monkeypatch.setattr(
        app_update_dialog,
        "planned_update_target",
        lambda ver, **_kw: {
            "mode": "setup",
            "target_dir": str(clean_install_dir),
            "target_exe": str(clean_install_dir / "COZONE.exe"),
        },
    )

    sample_sha = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
    total_bytes = 540 * 1024 * 1024
    resumed_bytes = 324 * 1024 * 1024
    info = _make_setup_info(
        version="1.1.0",
        current_version="1.0.9",
        asset_size=total_bytes,
        expected_sha256=sample_sha,
    )

    dlg = AppUpdateDialog(_fake_host(), preloaded_info=info, staging_root=tmp_path / "dlg_stage")
    try:
        dlg.show()
        dlg._set_error_diagnostics("错误诊断", "网络传输抖动，已自动保留断点分片")
        qapp.processEvents()

        # Verify all tooltips <= 20 non-whitespace chars
        for w in dlg.findChildren(QWidget):
            tip = str(w.toolTip() or "")
            if tip:
                assert len(re.sub(r"\s+", "", tip)) <= 20, f"Tooltip exceeds 20 chars: {tip!r}"

        # 2) Verify all 4 themes meet >= 4.5:1 WCAG contrast on every surface pair
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=qapp)
            qapp.processEvents()
            assert dlg._applied_theme == th
            c = dlg.theme_palette_tokens()
            assert _contrast_ratio(c["text"], c["bg"]) >= 4.5, f"{th} text/bg"
            assert _contrast_ratio(c["text"], c["card"]) >= 4.5, f"{th} text/card"
            assert _contrast_ratio(c["muted"], c["bg"]) >= 4.5, f"{th} muted/bg"
            assert _contrast_ratio(c["muted"], c["card"]) >= 4.5, f"{th} muted/card"
            assert _contrast_ratio(c["sha_fg"], c["sha_bg"]) >= 4.5, f"{th} sha_fg/sha_bg"
            assert _contrast_ratio(c["err_fg"], c["err_bg"]) >= 4.5, f"{th} err_fg/err_bg"
            assert _contrast_ratio(c["ok_fg"], c["ok_bg"]) >= 4.5, f"{th} ok_fg/ok_bg"
            assert not dlg.btn_install.icon().isNull()
            assert not dlg.btn_retry.icon().isNull()

        # 3) Verify breakpoint resume status text & SHA-256 verified badge UX
        dlg._clear_error_diagnostics()
        dlg.progress_bar.show()
        dlg._on_resumed(resumed_bytes, total_bytes)
        dlg._on_progress(60, "正在续传 COZONE-Setup-win64-v1.1.0.exe…", resumed_bytes, total_bytes)
        qapp.processEvents()

        assert dlg.latest_badge.text() == "断点续传"
        assert "已续传 324.0 MB / 总计 540.0 MB" in dlg.status_label.text()
        assert "60%" in dlg.status_label.text()

        # Transition to SHA-256 verified badge state while preserving clear visual proof for screenshots
        dlg._sha256_verified = True
        dlg._sync_sha256_badge()
        qapp.processEvents()
        assert dlg.sha256_badge.isVisible() is True
        assert dlg.sha256_badge.text() == "SHA-256 校验通过"

        # 4) Capture obsidian (dark) & alabaster (light) screenshots
        out_dir_env = os.environ.get("COZONE_S03_SCREEN_DIR", "").strip()
        extra_out_dir = Path(out_dir_env) if out_dir_env else None
        if extra_out_dir is not None:
            extra_out_dir.mkdir(parents=True, exist_ok=True)

        captured_lums: dict[str, float] = {}
        for shot_theme in ("obsidian", "alabaster"):
            studio_theme.apply(shot_theme, app=qapp)
            dlg.apply_theme()
            dlg.resize(580, max(388, dlg.sizeHint().height()))
            qapp.processEvents()

            pm = dlg.grab()
            assert not pm.isNull() and pm.width() >= 480 and pm.height() >= 280
            local_png = tmp_path / f"S03_{shot_theme}.png"
            assert pm.save(str(local_png), "PNG") is True
            assert local_png.is_file() and local_png.stat().st_size > 2000

            img = QImage(str(local_png))
            assert not img.isNull()
            corner = QColor(img.pixel(12, 12))
            captured_lums[shot_theme] = 0.2126 * corner.redF() + 0.7152 * corner.greenF() + 0.0722 * corner.blueF()

            if extra_out_dir is not None:
                dest_png = extra_out_dir / f"S03_{shot_theme}.png"
                shutil.copy2(local_png, dest_png)
                assert dest_png.is_file() and dest_png.stat().st_size > 2000

        assert captured_lums["obsidian"] < 0.15, f"Expected dark obsidian screenshot, lum={captured_lums['obsidian']}"
        assert captured_lums["alabaster"] > 0.85, f"Expected light alabaster screenshot, lum={captured_lums['alabaster']}"
    finally:
        _cleanup_dialog(qapp, dlg)
        studio_theme.apply(orig_theme, app=qapp)
        qapp.processEvents()


def test_dialog_e2e_interrupted_download_preserves_part_and_retry_resumes_206(
    qapp: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_local = tmp_path / "LocalAppData"
    monkeypatch.delenv("OG_EXTERNAL_TEST_PROFILE", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setattr(app_updater.sys, "frozen", False, raising=False)

    pe_bytes = app_updater.make_minimal_pe_bytes(b"DIALOG-E2E-206-RESUME-" * 8192)
    pe_sha = hashlib.sha256(pe_bytes).hexdigest()
    exe_name = "COZONE-Setup-win64-v1.1.0.exe"
    sums_bytes = f"{pe_sha}  {exe_name}\n".encode("utf-8")
    routes = {
        "/releases/download/v1.1.0/SHA256SUMS-win64.txt": sums_bytes,
        f"/releases/download/v1.1.0/{exe_name}": pe_bytes,
    }
    info = _make_setup_info(
        version="1.1.0",
        current_version="1.0.9",
        asset_size=len(pe_bytes),
        expected_sha256=pe_sha,
    )
    stage_root = tmp_path / "dlg_e2e_206"
    cut_bytes = 64 * 1024

    real_dl = app_updater.download_and_stage_release
    spawned: list[list[str]] = []
    drain_order: list[str] = []
    quits: list[int] = []

    app_updater.register_pre_update_drain_hook(lambda: drain_order.append("drained_handles"))
    monkeypatch.setattr(
        app_updater.subprocess,
        "Popen",
        lambda cmd, **_kw: (
            drain_order.append("spawned_setup"),
            spawned.append(list(cmd)),
            SimpleNamespace(pid=54321, poll=lambda: None),
        )[2],
    )

    with _RangeReleaseServer(routes) as srv:
        monkeypatch.setattr(
            app_update_dialog,
            "download_and_stage_release",
            lambda rel, **kw: real_dl(rel, fetcher=srv.fetcher, sys_platform="win32", **kw),
        )
        srv.mode = "drop_first_exe"
        srv.drop_after_bytes = cut_bytes

        dlg = AppUpdateDialog(
            _fake_host(),
            preloaded_info=info,
            request_app_quit=lambda: quits.append(1),
            staging_root=stage_root,
        )
        try:
            dlg.show()
            qapp.processEvents()

            # Attempt 1: network drop leaves .part intact and surfaces断点续传 retry hint
            dlg.btn_install.click()
            assert _spin(qapp, lambda: not dlg._running() and dlg.error_panel.isVisible())
            part_file = stage_root / "v1.1.0" / f"{exe_name}.part"
            assert part_file.is_file() and part_file.stat().st_size == cut_bytes
            assert "断点续传" in dlg.status_label.text()
            assert dlg.btn_retry.isVisible() and dlg.btn_retry.isEnabled()
            assert quits == []

            # Attempt 2: click 重试下载 -> HTTP 206 resume -> SHA-256 verified badge -> drain hook -> Setup.exe spawn
            srv.mode = "206"
            dlg.btn_retry.click()
            assert _spin(qapp, lambda: len(quits) == 1)
            assert dlg.sha256_badge.text() == "SHA-256 校验通过"
            assert drain_order == ["drained_handles", "spawned_setup"]
            assert len(spawned) == 1
            assert srv.bytes_served_per_exe_req == [cut_bytes, len(pe_bytes) - cut_bytes]
        finally:
            _cleanup_dialog(qapp, dlg)
