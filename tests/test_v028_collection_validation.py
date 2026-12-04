"""Fault injection never starts a native decoder or touches non-owned files."""
from __future__ import annotations

import io
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from cozone.core import collection_validation as V, media_transport as T
from cozone.core.audio_quality import inspect_audio_file
from cozone.core.errors import TransientError, UnsupportedError
from tests.test_v028_audio_quality import _wave_bytes


def owned(tmp_path):
    path = tmp_path / "owned.wav"
    path.write_bytes(_wave_bytes(rate=48000, channels=1, bits=24, frames=8))
    quality = inspect_audio_file(path)
    assert quality.lossless and quality.verified
    return path, quality


def frame_record(count):
    return (f"#tb 0: 1/48000\n#codec_id 0: pcm_s32le\n0, 0, 0, {count}, {count * 4}, "
            + "0" * 32 + "\n").encode()


@pytest.mark.parametrize("count", [0, 4, 9])
def test_exit_zero_with_short_or_extra_decoded_samples_is_not_complete(count):
    from cozone.core.audio_quality import AudioQuality

    with pytest.raises(UnsupportedError):
        V._check_decoded_frames(io.BytesIO(frame_record(count)),
            AudioQuality(codec="flac", sample_rate=48000, channels=1, lossless=True), 8, None, float("inf"))


@pytest.mark.parametrize("replace", [
    (b"1/48000", b"1/96000"), (b"pcm_s32le", b"pcm_s16le"), (b", 32, ", b", 16, "),
])
def test_wrong_rate_or_silently_reduced_pcm_width_is_rejected(replace):
    from cozone.core.audio_quality import AudioQuality

    with pytest.raises(UnsupportedError):
        V._check_decoded_frames(io.BytesIO(frame_record(8).replace(*replace)),
            AudioQuality(codec="flac", sample_rate=48000, channels=1, lossless=True), 8, None, float("inf"))


def test_real_decode_argv_has_forced_demux_local_protocol_and_s32_output(tmp_path, monkeypatch):
    path, quality = owned(tmp_path)
    calls = []

    class Handle:
        closed = False

        def Close(self):
            self.closed = True
            calls.append("close")

    class FakeProcess:
        returncode = 0
        _handle = Handle()

        def poll(self):
            return 0

        def wait(self, timeout=None):
            calls.append(("wait", timeout))
            return 0

    def popen(command, **kwargs):
        calls.append(command)
        assert command[command.index("-i") + 1] == str(path)
        assert command[command.index("-f") + 1] == "wav"
        assert command[command.index("-protocol_whitelist") + 1] == "file,pipe"
        assert command[command.index("-c:a") + 1] == "pcm_s32le"
        assert "-nostdin" in command and "-xerror" in command and kwargs["stdin"] == subprocess.DEVNULL
        kwargs["stdout"].write(frame_record(8))
        kwargs["stdout"].flush()
        return FakeProcess()

    monkeypatch.setattr(V.subprocess, "Popen", popen)
    V._decode_audio(path, quality, sys.executable)
    assert calls[-1] == "close" and ("wait", 3) in calls
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("reaped", [True, False])
def test_kill_failure_still_attempts_bounded_wait_and_retains_unknown_ownership(tmp_path, monkeypatch, reaped):
    path, quality = owned(tmp_path)
    calls = []
    monkeypatch.setattr(V, "_DECODER_FAULT", threading.Event())
    monkeypatch.setattr(V, "_RETAINED_DECODER_CLEANUPS", [])

    class Handle:
        closed = False

        def Close(self):
            self.closed = True
            calls.append("close")

    class FakeProcess:
        returncode = None
        _handle = Handle()

        def poll(self):
            calls.append("poll")
            return self.returncode

        def kill(self):
            calls.append("kill")
            raise PermissionError("synthetic denied kill")

        def wait(self, timeout=None):
            calls.append(("wait", timeout))
            if not reaped:
                raise subprocess.TimeoutExpired("synthetic", timeout)
            self.returncode = 0
            return 0

    fake = FakeProcess()
    popens = []
    monkeypatch.setattr(V.subprocess, "Popen", lambda *_a, **_kw: popens.append(fake) or fake)
    clock = iter((0, 999))
    monkeypatch.setattr(V, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _seconds: None))
    expected = TransientError if reaped else T.MediaCleanupError
    with pytest.raises(expected) as caught:
        V._decode_audio(path, quality, sys.executable)
    assert ("wait", 3) in calls and path.is_file()
    if reaped:
        assert fake._handle.closed and not V._DECODER_FAULT.is_set()
        assert caught.value.decode_cleanup_notes
    else:
        assert not fake._handle.closed and V._DECODER_FAULT.is_set()
        retained = caught.value.ownership
        assert retained["temporary"] == path and retained["process"] is fake
        assert retained["temp_identity"] == (path.stat().st_dev, path.stat().st_ino)
        assert retained["control_handle_retained"] and not retained["process_reaped"]
        with pytest.raises(T.MediaCleanupError):
            V._decode_audio(path, quality, sys.executable)
        assert len(popens) == 1
    assert list(tmp_path.iterdir()) == [path]
