"""Offline checks for resumable desktop updates. No real release or installer is used."""
from __future__ import annotations

import hashlib
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt

from cozone.core import app_updater as updater
from cozone.gui.studio import app_update_dialog as ui
from tests import qt_helpers


@pytest.fixture(scope="module")
def qapp(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def release(monkeypatch):
    monkeypatch.setattr(updater, "_verified_setups", {})
    data = updater.make_minimal_pe_bytes(b"offline-update" * 64)
    version = "9.8.7"
    base = f"https://github.com/{updater.GITHUB_REPO}/releases/download/v{version}/"
    name = f"COZONE-Setup-win64-v{version}.exe"
    info = updater.AppReleaseInfo(
        version=version, tag_name=f"v{version}", html_url=updater.RELEASES_WEB_URL, body="", published_at="",
        full_asset_url=base + name, full_asset_name=name, full_asset_size=len(data),
        lite_asset_url="", lite_asset_name="", lite_asset_size=0, sha256_url=base + "SHA256SUMS-win64.txt",
        update_available=True, current_version="9.8.6", current_variant="full",
        expected_sha256=hashlib.sha256(data).hexdigest(),
    )
    return info, data


def _part(root: Path, info) -> Path:
    directory = root / f"v{info.version}"
    directory.mkdir(exist_ok=True)
    return directory / (info.full_asset_name + ".part")


def _stage(root: Path, info, get_asset, **kw) -> Path:
    def fetch(url, *, headers=None, **_):
        if url == info.sha256_url:
            return f"{info.expected_sha256}  {info.full_asset_name}\n".encode()
        assert url == info.full_asset_url
        return get_asset((headers or {}).get("Range"))

    return updater.download_and_stage_release(
        info, staging_root=root, sys_platform="win32", fetcher=fetch, **kw
    )


@pytest.mark.parametrize("length_header", [True, False])
def test_interruption_survives_idle_close_and_startup_then_resumes(qapp, release, tmp_path, length_header):
    info, data = release
    split = 256
    headers = {"Content-Length": str(len(data))} if length_header else {}
    partial = SimpleNamespace(status_code=200, content=data[:split], headers=headers)
    with pytest.raises(updater.AppUpdateError, match="中断"):
        _stage(tmp_path, info, lambda _: partial)
    assert updater.inspect_partial_download(info, tmp_path) == split

    dlg = ui.AppUpdateDialog(preloaded_info=info, staging_root=tmp_path)
    try:
        dlg.reject()  # choosing "later" is different from cancelling a running download
        assert updater.inspect_partial_download(info, tmp_path) == split
    finally:
        dlg.deleteLater()
    updater.cleanup_staging_leftovers(tmp_path)
    assert updater.inspect_partial_download(info, tmp_path) == split

    def get_tail(request_range):
        assert request_range == f"bytes={split}-"
        return SimpleNamespace(
            status_code=206, content=data[split:],
            headers={"Content-Range": f"bytes {split}-{len(data)-1}/{len(data)}"},
        )

    path = _stage(tmp_path, info, get_tail)
    assert path.read_bytes() == data
    assert updater._lookup_verified_setup(path) == info.expected_sha256
    assert not list(tmp_path.rglob("*.part*"))


@pytest.mark.parametrize("bad_headers", ["missing_range", "short_range"])
def test_ambiguous_206_is_never_appended(release, tmp_path, bad_headers):
    info, data = release
    _part(tmp_path, info).write_bytes(data[:128])
    requests = []

    def get_asset(request_range):
        requests.append(request_range)
        if request_range:
            if bad_headers == "missing_range":
                return SimpleNamespace(
                    status_code=206, content=b"x" * (len(data) - 128),
                    headers={"Content-Length": str(len(data) - 128)},
                )
            return SimpleNamespace(
                status_code=206, content=data[128:256],
                headers={"Content-Range": f"bytes 128-255/{len(data)}"},
            )
        return SimpleNamespace(status_code=200, content=data, headers={})

    path = _stage(tmp_path, info, get_asset)
    assert requests == ["bytes=128-", None]
    assert path.read_bytes() == data


def test_idle_cleanup_drops_old_or_incomplete_metadata(release, tmp_path):
    info, data = release
    part = _part(tmp_path, info)
    part.write_bytes(data[:128])
    updater._write_part_meta(part, {"url": info.full_asset_url, "total_size": len(data)})
    updater.cleanup_staging_leftovers(tmp_path)
    assert not part.exists()


def test_stale_signals_cannot_change_a_retry_or_discard_its_partial(qapp, release, tmp_path):
    info, data = release
    part = _part(tmp_path, info)
    part.write_bytes(data[:128])
    dlg = ui.AppUpdateDialog(preloaded_info=info, staging_root=tmp_path)
    previous = ui._ApplyWorker(info, staging_root=tmp_path)
    current = ui._ApplyWorker(info, staging_root=tmp_path)
    try:
        previous.progress.connect(dlg._on_progress, Qt.QueuedConnection)
        previous.sha256_ready.connect(dlg._on_sha256_ready, Qt.QueuedConnection)
        previous.failed.connect(dlg._on_apply_failed, Qt.QueuedConnection)
        previous.progress.emit(42, "旧下载", 64, len(data))
        previous.sha256_ready.emit("0" * 64)
        previous.failed.emit("SHA-256 校验失败")
        dlg._worker, dlg._worker_mode = current, "apply"
        qapp.processEvents()
        assert not dlg._last_apply_failed
        assert dlg._verified_sha256 == info.expected_sha256
        assert dlg.progress_bar.value() != 42
        assert part.read_bytes() == data[:128]
        current.failed.connect(dlg._on_apply_failed)
        current.failed.emit("网络中断")
        assert dlg.sha256_badge.text() == "待校验"
        assert "断点续传" in dlg.status_label.text()
    finally:
        dlg._worker, dlg._worker_mode = None, ""
        dlg.close()
        dlg.deleteLater()


def test_resume_fallback_and_launch_show_actual_stage(qapp, release, tmp_path):
    info, _ = release
    dlg = ui.AppUpdateDialog(preloaded_info=info, staging_root=tmp_path)
    try:
        dlg._on_resumed(400, 1000)
        dlg._on_progress(20, "正在下载 installer…", 200, 1000)
        assert dlg.latest_badge.text() == "下载中"
        assert "续传" not in dlg.status_label.text()
        dlg._on_resumed(500, 1000)
        dlg._on_progress(42, "正在续传 installer…", 500, 1000)
        assert "50%" in dlg.status_label.text()
        dlg._on_progress(100, "安装程序已就绪，准备启动安装", 1000, 1000)
        assert dlg.current_stage() == "launch"
        assert "就绪" in dlg.status_label.text()
    finally:
        dlg.close()
        dlg.deleteLater()


def test_burst_of_chunks_is_coalesced_without_losing_completion_or_large_sizes(
    qapp, release, tmp_path, monkeypatch,
):
    info, _ = release
    events = []
    total = 2**31
    monkeypatch.setattr(ui, "time", SimpleNamespace(monotonic=lambda: 1.0))

    def simulate_download(_info, *, progress_cb, **_):
        for i in range(1, 8193):
            progress_cb(5 + i * 75 // 8192, "正在下载", total * i // 8192, total)
        progress_cb(82, "正在校验", total, total)
        progress_cb(100, "已就绪", total, total)
        return tmp_path / info.full_asset_name

    monkeypatch.setattr(ui, "download_and_stage_release", simulate_download)
    worker = ui._ApplyWorker(info, staging_root=tmp_path)
    worker.progress.connect(lambda *args: events.append(args))
    worker.run()
    assert 3 <= len(events) <= 5
    assert [ev[0] for ev in events[-3:]] == [80, 82, 100]
    assert all(ev[3] == total for ev in events)


def test_cancel_removes_only_the_selected_release(qapp, release, tmp_path, monkeypatch):
    info, data = release
    other = tmp_path / "v9.8.6" / "COZONE-Setup-win64-v9.8.6.exe.part"
    other.parent.mkdir()
    other.write_bytes(b"other release")
    part = _part(tmp_path, info)
    cancel = threading.Event()

    def simulate_download(_info, **_):
        part.write_bytes(data[:128])
        cancel.set()
        raise updater.AppUpdateError("已取消更新")

    monkeypatch.setattr(ui, "download_and_stage_release", simulate_download)
    worker = ui._ApplyWorker(info, staging_root=tmp_path, cancel_event=cancel)
    worker.run()
    assert not part.exists()
    assert other.read_bytes() == b"other release"
