import io
import json
from pathlib import Path
import os
import subprocess
import threading
import time
import uuid
import wave

import pytest

from cozone.core.collection_connection import ConnectionSelection, connection_output_path, create_connection_spec
from cozone.core.audio_quality import AudioQuality
from cozone.core import collection_connection_ipc as IPC
from cozone.core.events import Emitter, StopRequested
from cozone.core.errors import PermanentError, UnsupportedError
from cozone.engines import collection_connection_engine as E
from test_v028_ebook_validation import pdf_bytes


def spec_for(tmp_path, **changes):
    fields = dict(kind="ebooks", provider_id="archive_books", item_id="sample", option_id="original-pdf", title="公开测试书",
                  format="pdf", mime="application/pdf", source_url="https://archive.org/details/sample", origin="https://archive.org",
                  connection_id="1" * 32, grant_id="2" * 32, request_id=3, generation=4,
                  expires_at=time.monotonic() + 900, spec_id="a" * 32)
    fields.update(changes)
    return create_connection_spec(ConnectionSelection(**fields), tmp_path / "output", selected=True)


def emitter():
    value = Emitter(io.StringIO())
    events = []
    value._send = events.append
    return value, events


class BrowserConnection:
    def __init__(self, raw, *, before_complete=None, before_claimed=None, messages=None):
        self.raw, self.before_complete, self.before_claimed, self.messages = raw, before_complete, before_claimed, messages
        self.incoming, self.sent = [], []
        self.closed = False
        self.file_existed_at_close = None
        self.stage = None

    def send_bytes(self, raw):
        message = IPC.decode_message(raw)
        self.sent.append(message)
        if message["t"] == "hello":
            self.stage = Path(message["stage"]["path"])
            if not self.messages or self.messages[0]["t"] != "error":
                self.stage.write_bytes(self.raw)
            self.incoming = self.messages or [
                {"v": 1, "t": "ready"},
                {"v": 1, "t": "progress", "received": len(self.raw), "total": len(self.raw)},
                {"v": 1, "t": "completed", "received": len(self.raw)},
            ]
        elif message["t"] == "claim":
            self.incoming.append({"v": 1, "t": "claimed"})
        elif message["t"] == "release":
            self.incoming.append({"v": 1, "t": "released"})

    def poll(self, timeout=0):
        return bool(self.incoming)

    def recv_bytes(self, maximum):
        message = self.incoming.pop(0)
        if message["t"] == "completed" and self.before_complete is not None:
            self.before_complete()
        if message["t"] == "claimed" and self.before_claimed is not None:
            self.before_claimed()
        return IPC.encode_message(message)

    def close(self):
        self.closed = True
        self.file_existed_at_close = self.stage is not None and self.stage.exists()


def install_connection(monkeypatch, connection):
    monkeypatch.setenv(IPC.PIPE_ENV, r"\\.\pipe\og-collection-" + "b" * 32)
    monkeypatch.setenv(IPC.NONCE_ENV, "c" * 64)

    def connect(**kwargs):
        assert IPC.PIPE_ENV not in E.os.environ and IPC.NONCE_ENV not in E.os.environ
        assert kwargs["environ"][IPC.NONCE_ENV] == "c" * 64
        return connection

    monkeypatch.setattr(E, "open_client_from_environment", connect)


def test_completed_real_pdf_is_validated_then_published_original_bytes(tmp_path, monkeypatch):
    raw = pdf_bytes()
    connection = BrowserConnection(raw)
    install_connection(monkeypatch, connection)
    spec, (em, events) = spec_for(tmp_path, size_bytes=len(raw)), emitter()
    E.CollectionConnectionEngine().run(spec, em)
    target = connection_output_path(spec)
    assert target.read_bytes() == raw and em.ok == 1 and em.fail == 0
    assert connection.closed and not connection.stage.parent.exists()
    assert [e["t"] for e in connection.sent] == ["hello", "claim", "release"]
    assert connection.sent[-1]["published"] is True
    assert [e for e in events if e["t"] == "file"][-1]["path"] == str(target)
    assert "archive.org" not in json.dumps(connection.sent) and "cccccccc" not in json.dumps(connection.sent)


def test_login_html_is_not_published_as_pdf_and_owned_stage_is_removed(tmp_path, monkeypatch):
    connection = BrowserConnection(b"<html><form>Sign in</form></html>")
    install_connection(monkeypatch, connection)
    spec, (em, _) = spec_for(tmp_path), emitter()
    with pytest.raises(UnsupportedError):
        E.CollectionConnectionEngine().run(spec, em)
    assert not connection_output_path(spec).exists() and not connection.stage.parent.exists()
    assert connection.sent[-1] == {"v": 1, "t": "release", "published": False}


def test_file_mutation_after_validation_prevents_publish(tmp_path, monkeypatch):
    connection = BrowserConnection(pdf_bytes())
    install_connection(monkeypatch, connection)
    original = E._validate_payload

    def mutate(path, intent, spec, cancel):
        result = original(path, intent, spec, cancel)
        raw = path.read_bytes()
        path.write_bytes(raw.replace(b"300 300", b"301 300"))
        return result

    monkeypatch.setattr(E, "_validate_payload", mutate)
    spec, (em, _) = spec_for(tmp_path), emitter()
    with pytest.raises(UnsupportedError, match="内容发生变化"):
        E.CollectionConnectionEngine().run(spec, em)
    assert not connection_output_path(spec).exists()
    assert not connection.stage.parent.exists()


def test_uncertain_decoder_cleanup_has_priority_and_keeps_exact_owned_stage(tmp_path, monkeypatch):
    connection = BrowserConnection(pdf_bytes())
    install_connection(monkeypatch, connection)
    failure = RuntimeError("decoder ownership uncertain")
    failure.cleanup_uncertain = True

    def fail(path, intent, spec, cancel):
        em.control.put({"op": "stop", "why": "cancel"})
        raise failure

    monkeypatch.setattr(E, "_validate_payload", fail)
    spec, (em, _) = spec_for(tmp_path), emitter()
    with pytest.raises(RuntimeError) as observed:
        E.CollectionConnectionEngine().run(spec, em)
    assert observed.value is failure and connection.stage.read_bytes() == connection.raw
    assert [m["t"] for m in connection.sent] == ["hello", "claim"]
    assert not connection_output_path(spec).exists()
    # This case uses no real decoder. Release its simulated retained owner.
    E._RETAINED_STAGES[:] = [row for row in E._RETAINED_STAGES if row[0] != connection.stage]
    connection.stage.unlink(); connection.stage.parent.rmdir()


def test_cancel_after_native_completion_cleans_only_finished_owned_stage(tmp_path, monkeypatch):
    spec, (em, _) = spec_for(tmp_path), emitter()
    connection = BrowserConnection(pdf_bytes(), before_complete=lambda: em.control.put({"op": "stop", "why": "cancel"}))
    install_connection(monkeypatch, connection)
    with pytest.raises(StopRequested):
        E.CollectionConnectionEngine().run(spec, em)
    assert not connection_output_path(spec).exists()
    # IPC observed cancellation before delivering completed: no claim occurred,
    # so the GUI remains the owner and performs terminal cleanup on disconnect.
    assert connection.stage.exists() and connection.sent[-1]["t"] == "cancel"
    connection.stage.unlink(); connection.stage.parent.rmdir()


def test_cancel_during_claimed_reply_cleans_finished_worker_owned_stage(tmp_path, monkeypatch):
    spec, (em, _) = spec_for(tmp_path), emitter()
    connection = BrowserConnection(pdf_bytes(), before_claimed=lambda: em.control.put({"op": "stop", "why": "cancel"}))
    install_connection(monkeypatch, connection)
    with pytest.raises(StopRequested):
        E.CollectionConnectionEngine().run(spec, em)
    assert not connection_output_path(spec).exists() and not connection.stage.parent.exists()
    assert connection.sent[-1] == {"v": 1, "t": "release", "published": False}


def test_oversize_before_completion_cancels_browser_without_racing_its_file(tmp_path, monkeypatch):
    connection = BrowserConnection(b"part", messages=[{"v": 1, "t": "ready"},
        {"v": 1, "t": "progress", "received": 2 * 1024 ** 2, "total": 2 * 1024 ** 2}])
    install_connection(monkeypatch, connection)
    spec, (em, _) = spec_for(tmp_path), emitter()
    spec.options.max_file_mb = 1
    with pytest.raises(UnsupportedError, match="大小上限"):
        E.CollectionConnectionEngine().run(spec, em)
    assert connection.file_existed_at_close is True
    assert connection.sent[-1] == {"v": 1, "t": "cancel"}
    assert not connection_output_path(spec).exists()
    # The simulated native owner is terminal now; its side performs cleanup.
    connection.stage.unlink(); connection.stage.parent.rmdir()


def test_existing_regular_file_is_not_reconnected_or_overwritten(tmp_path, monkeypatch):
    spec, (em, _) = spec_for(tmp_path), emitter()
    target = connection_output_path(spec)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"existing-user-file")
    monkeypatch.setattr(E, "open_client_from_environment", lambda **k: pytest.fail("connected existing file"))
    E.CollectionConnectionEngine().run(spec, em)
    assert target.read_bytes() == b"existing-user-file" and em.skip == 1


def test_dry_run_has_no_connection_or_output_directory(tmp_path, monkeypatch):
    spec, (em, events) = spec_for(tmp_path), emitter()
    spec.options.dry_run = True
    monkeypatch.setattr(E, "open_client_from_environment", lambda **k: pytest.fail("dry run connected"))
    E.CollectionConnectionEngine().run(spec, em)
    assert not Path(spec.out_dir).exists()
    assert next(e for e in events if e["t"] == "file")["dry_run"] is True


def test_finite_coordinator_budget_refuses_before_browser_or_directory(tmp_path, monkeypatch):
    from cozone.core.bandwidth_budget import BudgetLease, ENV_KEY

    spec, (em, _) = spec_for(tmp_path), emitter()
    env = BudgetLease("f" * 32, 1, object(), 1024).worker_env({})
    monkeypatch.setenv(ENV_KEY, env[ENV_KEY])
    monkeypatch.setattr(E, "open_client_from_environment", lambda **k: pytest.fail("finite budget connected"))
    with pytest.raises(PermanentError, match="共享限速"):
        E.CollectionConnectionEngine().run(spec, em)
    assert not Path(spec.out_dir).exists()


def test_source_error_message_cannot_leak_remote_address(tmp_path, monkeypatch):
    connection = BrowserConnection(b"", messages=[{"v": 1, "t": "error", "code": "expired", "message": "重新连接"}])
    install_connection(monkeypatch, connection)
    spec, (em, _) = spec_for(tmp_path), emitter()
    with pytest.raises(PermanentError, match="会话未连接或已过期"):
        E.CollectionConnectionEngine().run(spec, em)
    assert not connection_output_path(spec).exists()
    assert not connection.stage.parent.exists()
    assert [message["t"] for message in connection.sent] == ["hello"]


@pytest.mark.parametrize("raw", [b"<html><form>Sign in</form></html>", b'{"error":"expired"}', b"\0unrecognized bytes", b"fLaCnot-an-mp3"])
def test_nonlossless_music_does_not_publish_login_or_wrong_format_bytes(tmp_path, monkeypatch, raw):
    connection = BrowserConnection(raw)
    install_connection(monkeypatch, connection)
    spec, (em, _) = spec_for(tmp_path, kind="music", provider_id="archive_music", option_id="mp3", format="mp3", mime="audio/mpeg"), emitter()
    with pytest.raises(UnsupportedError):
        E.CollectionConnectionEngine().run(spec, em)
    assert not connection_output_path(spec).exists()


def encoded_audio(tmp_path, format):
    import imageio_ffmpeg

    source = tmp_path / "source.wav"
    with wave.open(str(source), "wb") as stream:
        stream.setnchannels(1); stream.setsampwidth(2); stream.setframerate(8000)
        stream.writeframes(b"\xe8\x03\x18\xfc" * 400)
    target = tmp_path / ("encoded." + format)
    environment = {key: value for key, value in os.environ.items() if key.upper() not in ("FFREPORT", "IMAGEIO_FFMPEG_EXE")}
    process = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-v", "error",
        "-protocol_whitelist", "file,pipe", "-i", str(source), "-c:a", "libmp3lame" if format == "mp3" else "flac",
        "-f", format, str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=10, env=environment)
    assert process.returncode == 0, process.stderr.decode("utf-8", "replace")
    return target.read_bytes()


def test_real_encoded_mp3_remains_downloadable_without_claiming_lossless(tmp_path, monkeypatch):
    raw = encoded_audio(tmp_path, "mp3")
    connection = BrowserConnection(raw)
    install_connection(monkeypatch, connection)
    spec, (em, events) = spec_for(tmp_path, kind="music", provider_id="archive_music", option_id="mp3", format="mp3", mime="audio/mpeg"), emitter()
    E.CollectionConnectionEngine().run(spec, em)
    assert connection_output_path(spec).read_bytes() == raw and em.ok == 1
    assert "格式头已确认" in next(e for e in events if e["t"] == "file")["msg"]


def test_actual_valid_flac_cannot_be_renamed_as_the_selected_mp3(tmp_path, monkeypatch):
    raw = encoded_audio(tmp_path, "flac")
    connection = BrowserConnection(raw)
    install_connection(monkeypatch, connection)
    spec, (em, _) = spec_for(tmp_path, kind="music", provider_id="archive_music", option_id="mp3", format="mp3", mime="audio/mpeg",
        quality=AudioQuality(codec="flac", container="flac", lossless=True), lossless_only=True), emitter()
    with pytest.raises(UnsupportedError, match="实际音乐格式"):
        E.CollectionConnectionEngine().run(spec, em)
    assert not connection_output_path(spec).exists() and not connection.stage.parent.exists()


@pytest.mark.skipif(E.os.name != "nt", reason="AF_PIPE is Windows-only")
def test_real_authenticated_pipe_stream_and_real_pdf_validation(tmp_path, monkeypatch):
    from multiprocessing.connection import Listener

    address = r"\\.\pipe\og-collection-" + uuid.uuid4().hex
    key = bytes.fromhex("c" * 64)
    listener = Listener(address, family="AF_PIPE", authkey=key)
    raw, failures, received = pdf_bytes(), [], []

    def server():
        try:
            with listener.accept() as channel:
                hello = IPC.receive_message(channel, timeout=3)
                received.append(hello)
                Path(hello["stage"]["path"]).write_bytes(raw)
                IPC.send_message(channel, {"v": 1, "t": "ready"})
                IPC.send_message(channel, {"v": 1, "t": "progress", "received": len(raw), "total": len(raw)})
                IPC.send_message(channel, {"v": 1, "t": "completed", "received": len(raw)})
                assert IPC.receive_message(channel, timeout=3) == {"v": 1, "t": "claim"}
                IPC.send_message(channel, {"v": 1, "t": "claimed"})
                received.append(IPC.receive_message(channel, timeout=3))
                IPC.send_message(channel, {"v": 1, "t": "released"})
        except BaseException as error:
            failures.append(error)

    thread = threading.Thread(target=server)
    thread.start()
    monkeypatch.setenv(IPC.PIPE_ENV, address)
    monkeypatch.setenv(IPC.NONCE_ENV, key.hex())
    spec, (em, _) = spec_for(tmp_path), emitter()
    try:
        E.CollectionConnectionEngine().run(spec, em)
    finally:
        thread.join(4)
        listener.close()
    assert not thread.is_alive() and not failures
    assert received[-1] == {"v": 1, "t": "release", "published": True}
    assert connection_output_path(spec).read_bytes() == raw and em.ok == 1
