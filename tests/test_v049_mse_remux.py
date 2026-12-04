"""v0.49 P6 MSE remux：真实 FFmpeg 媒体验证单轨 rebase/双轨合并/WebM 分存（禁网，本地 lavfi）。"""
from __future__ import annotations

import re
import subprocess

import pytest

from cozone.core import mse_remux as MR
from cozone.core.mse_recorder import TrackResult
from tests.site_server import ffmpeg_exe

CNW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _duration(path, ff):
    p = subprocess.run([ff, "-hide_banner", "-i", str(path), "-f", "null", "-"],
                       capture_output=True, timeout=60, creationflags=CNW)
    m = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", p.stderr.decode("utf-8", "replace"))
    assert m, p.stderr.decode("utf-8", "replace")[-300:]
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def _gen_fmp4(folder, ff, *, video=True, audio=True, offset="0"):
    inputs = []
    if video:
        inputs += ["-f", "lavfi", "-i", "testsrc=size=160x90:rate=10"]
    if audio:
        inputs += ["-f", "lavfi", "-i", "sine=frequency=440"]
    codecs = []
    if video:
        codecs += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                   "-g", "10", "-keyint_min", "10", "-sc_threshold", "0"]
    if audio:
        codecs += ["-c:a", "aac", "-b:a", "48k"]
    args = [*inputs, "-t", "3", *codecs, "-output_ts_offset", offset,
            "-f", "hls", "-hls_time", "1", "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4",
            "-hls_fmp4_init_filename", "init.mp4", "-hls_segment_filename", "seg%d.m4s", "index.m3u8"]
    p = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", *args], cwd=str(folder),
                       capture_output=True, timeout=120, creationflags=CNW)
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")[-300:]
    init = (folder / "init.mp4").read_bytes()
    return init + b"".join((folder / f"seg{i}.m4s").read_bytes() for i in range(3))


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    ff = ffmpeg_exe()
    base = tmp_path_factory.mktemp("mse-remux")
    muxed = base / "muxed"
    muxed.mkdir()
    muxed_run = _gen_fmp4(muxed, ff, offset="120")          # mid-stream: absolute ts offset
    video = base / "video"
    video.mkdir()
    video_run = _gen_fmp4(video, ff, audio=False)
    audio = base / "audio"
    audio.mkdir()
    audio_run = _gen_fmp4(audio, ff, video=False)
    return ff, muxed_run, video_run, audio_run


def test_single_track_rebases_offset_to_zero(runs, tmp_path):
    ff, muxed_run, _, _ = runs
    track = TrackResult(sb="v", mime="video/mp4", extension="mp4", data=muxed_run, switched=False)
    out = MR.remux_recordings([track], tmp_path, ffmpeg=ff)
    assert len(out) == 1 and out[0].exists()
    assert 2.5 <= _duration(out[0], ff) <= 3.5
    assert not (tmp_path / ".mse-work").exists()              # work dir cleaned


def test_dual_track_merges(runs, tmp_path):
    ff, _, video_run, audio_run = runs
    tracks = [TrackResult(sb="v", mime="video/mp4", extension="mp4", data=video_run, switched=False),
              TrackResult(sb="a", mime="audio/mp4", extension="m4a", data=audio_run, switched=False)]
    out = MR.remux_recordings(tracks, tmp_path, ffmpeg=ff)
    assert len(out) == 1 and out[0].name == "recording.mp4"
    assert 2.5 <= _duration(out[0], ff) <= 3.5


def test_webm_saved_as_is(runs, tmp_path):
    ff, _, _, _ = runs
    payload = b"\x1a\x45\xdf\xa3" + b"webm-payload" * 100
    track = TrackResult(sb="w", mime="video/webm", extension="webm", data=payload, switched=False)
    out = MR.remux_recordings([track], tmp_path, ffmpeg=ff)
    assert len(out) == 1 and out[0].suffix == ".webm"
    assert out[0].read_bytes() == payload