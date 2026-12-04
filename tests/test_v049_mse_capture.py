"""v0.49 P6 MSE 桥接链路：console 消息 → MSERecorder → remux 产出可播放文件（禁网，本地 lavfi）。"""
from __future__ import annotations

import base64
import json
import re
import subprocess

import pytest

from cozone.core.mse_recorder import MSERecorder
from cozone.gui import media_capture_browser as B
from tests.site_server import ffmpeg_exe

CNW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _duration(path, ff):
    p = subprocess.run([ff, "-hide_banner", "-i", str(path), "-f", "null", "-"],
                       capture_output=True, timeout=60, creationflags=CNW)
    m = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", p.stderr.decode("utf-8", "replace"))
    assert m, p.stderr.decode("utf-8", "replace")[-300:]
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def _segments(folder, ff):
    args = ["-f", "lavfi", "-i", "testsrc=size=160x90:rate=10",
            "-f", "lavfi", "-i", "sine=frequency=440",
            "-t", "3", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-g", "10", "-keyint_min", "10", "-sc_threshold", "0", "-c:a", "aac", "-b:a", "48k",
            "-f", "hls", "-hls_time", "1", "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4",
            "-hls_fmp4_init_filename", "init.mp4", "-hls_segment_filename", "seg%d.m4s", "index.m3u8"]
    p = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", *args], cwd=str(folder),
                       capture_output=True, timeout=120, creationflags=CNW)
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")[-300:]
    init = (folder / "init.mp4").read_bytes()
    segs = [(folder / f"seg{i}.m4s").read_bytes() for i in range(3)]
    return ff, init, segs


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    return _segments(tmp_path_factory.mktemp("mse-capture"), ffmpeg_exe())


def _msg(token, sb, mime, raw):
    return B.MSE_PREFIX + json.dumps({"v": 1, "token": token, "type": "data",
                                      "sb": sb, "mime": mime,
                                      "data": base64.b64encode(raw).decode("ascii")})


def _armed(widget):
    widget._active = True
    widget._mse_token = "tok"
    widget._mse_recorder = MSERecorder()
    widget._mse_recording = True


def test_bridge_records_and_remuxes_playable(request, media, tmp_path):
    from tests import qt_helpers
    ff, init, segs = media
    app = qt_helpers.qapp(request)
    widget = B.MediaCaptureBrowser()
    try:
        _armed(widget)
        progress, saved = [], []
        widget.recording_progress.connect(progress.append)
        widget.recording_saved.connect(saved.append)
        widget._mse_message(_msg("tok", "v", "video/mp4", init))
        for seg in segs:
            widget._mse_message(_msg("tok", "v", "video/mp4", seg))
        assert progress and progress[-1]["bytes"] > 0
        assert widget._mse_recorder.total == len(init) + sum(len(s) for s in segs)
        paths = widget.stop_recording()
        assert paths and saved == [paths]
        assert all(p.exists() for p in paths)
        assert 2.5 <= _duration(paths[0], ff) <= 3.5
        assert not widget.recording
    finally:
        widget.close_capture()
        widget.deleteLater()
        app.processEvents()


def test_bridge_rejects_wrong_token_oversize_and_non_data(request, media):
    from tests import qt_helpers
    _, init, _ = media
    app = qt_helpers.qapp(request)
    widget = B.MediaCaptureBrowser()
    try:
        _armed(widget)
        widget._mse_message(_msg("wrong", "v", "video/mp4", init))
        widget._mse_message("x" * (B.MAX_MSE_MESSAGE_BYTES + 1))
        widget._mse_message(B.MSE_PREFIX + json.dumps({"v": 1, "token": "tok", "type": "track", "sb": "v"}))
        widget._mse_message(B.MSE_PREFIX + "not-json")
        assert widget._mse_recorder.total == 0
        assert widget.recording
    finally:
        widget.close_capture()
        widget.deleteLater()
        app.processEvents()


def test_bridge_cap_auto_stops(request, media):
    from tests import qt_helpers
    _, init, segs = media
    app = qt_helpers.qapp(request)
    widget = B.MediaCaptureBrowser()
    try:
        widget._active = True
        widget._mse_token = "tok"
        widget._mse_recorder = MSERecorder(max_bytes=len(init) + len(segs[0]))
        widget._mse_recording = True
        widget._mse_message(_msg("tok", "v", "video/mp4", init))
        widget._mse_message(_msg("tok", "v", "video/mp4", segs[0]))
        widget._mse_message(_msg("tok", "v", "video/mp4", segs[1]))
        assert widget._mse_recorder is None or not widget.recording
    finally:
        widget.close_capture()
        widget.deleteLater()
        app.processEvents()


def test_start_recording_requires_active_page_and_script(request):
    from tests import qt_helpers
    app = qt_helpers.qapp(request)
    widget = B.MediaCaptureBrowser()
    try:
        assert widget.start_recording() is False
        widget._active = True
        assert widget.start_recording() is False        # no page / no script
        assert not widget.recording
        assert widget.stop_recording() == []
    finally:
        widget.close_capture()
        widget.deleteLater()
        app.processEvents()