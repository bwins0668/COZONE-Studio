"""The private pipe speaks bounded JSON and standard mutual HMAC, never pickle."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

import pytest

from cozone.core import collection_connection_ipc as ipc


def hello():
    return {"v": 1, "t": "hello", "task_id": "a" * 32, "grant_id": "b" * 32,
            "intent_digest": "c" * 64,
            "stage": {"directory": "C:/owned/stage", "path": "C:/owned/stage/payload.part",
                      "max_bytes": 1024}}


@pytest.mark.parametrize("message", [hello(), {"v": 1, "t": "ready"},
    {"v": 1, "t": "progress", "received": 2, "total": None},
    {"v": 1, "t": "progress", "received": 2, "total": 2},
    {"v": 1, "t": "completed", "received": 2},
    {"v": 1, "t": "error", "code": "expired", "message": "请重新连接来源"},
    {"v": 1, "t": "cancel"}, {"v": 1, "t": "cancelled"},
    {"v": 1, "t": "release", "published": True}, {"v": 1, "t": "released"}])
def test_closed_schema_roundtrip_is_inert(message, monkeypatch):
    def no_io(*_args, **_kwargs):
        raise AssertionError("pure message validation touched a file")
    monkeypatch.setattr(Path, "stat", no_io)
    raw = ipc.encode_message(message)
    assert ipc.decode_message(raw) == message
    assert len(raw) <= 65536


@pytest.mark.parametrize("kind", ["claim", "claimed"])
def test_stage_handoff_messages_are_empty_and_reject_extra_fields(kind):
    message = {"v": 1, "t": kind}
    assert ipc.decode_message(ipc.encode_message(message)) == message
    with pytest.raises(ipc.ConnectionProtocolError):
        ipc.encode_message({**message, "path": "C:/unbound/payload.part"})


@pytest.mark.parametrize("message", [
    {"v": True, "t": "ready"}, {"v": 2, "t": "ready"}, {"v": 1, "t": "credentials"},
    {"v": 1, "t": "ready", "cookie": "private"},
    {"v": 1, "t": "progress", "received": True, "total": 10},
    {"v": 1, "t": "progress", "received": -1, "total": None},
    {"v": 1, "t": "progress", "received": 2, "total": 1},
    {"v": 1, "t": "progress", "received": 0, "total": 2 ** 30 + 1},
    {"v": 1, "t": "release", "published": 1},
    {"v": 1, "t": "error", "code": "raw", "message": "x"},
    {"v": 1, "t": "error", "code": "network", "message": "https://site.invalid/?secret=x"},
    {"v": 1, "t": "error", "code": "network", "message": "Cookie: private"},
    {"v": 1, "t": "completed", "received": 2, "payload": "bytes"},
])
def test_unknown_credentials_payload_and_invalid_types_are_rejected(message):
    with pytest.raises(ipc.ConnectionProtocolError):
        ipc.encode_message(message)


@pytest.mark.parametrize("bad", [
    "C:/owned/other/payload.part", "../payload.part", "C:/owned/stage/../payload.part",
    "C:/owned/stage/CON", "C:/owned/stage/aux.txt", "C:/owned/stage/payload.part:stream",
    "//host/share/payload.part", "\\\\?\\C:\\owned\\stage\\payload.part",
    "C:/owned/stage/payload.part.", "C:/owned/stage/payload\n.part",
])
def test_stage_is_only_an_exact_local_child_path(bad):
    message = hello()
    message["stage"]["path"] = bad
    with pytest.raises(ipc.ConnectionProtocolError):
        ipc.encode_message(message)


@pytest.mark.parametrize("raw", [
    b'{"v":1,"v":1,"t":"ready"}', b'{"v":1,"t":"progress","received":NaN,"total":null}',
    b'{"v":1,"t":"progress","received":Infinity,"total":null}', b"\xff", b"[]", b"", b" " * 65537,
    (b"[" * 1100) + (b"]" * 1100),
])
def test_raw_message_rejects_duplicates_constants_encoding_and_budget(raw):
    with pytest.raises(ipc.ConnectionProtocolError):
        ipc.decode_message(raw)


def test_environment_is_only_exact_local_pipe_and_fixed_nonce():
    pipe = "\\\\.\\pipe\\og-collection-" + "1" * 32
    assert ipc.connection_environment({ipc.PIPE_ENV: pipe, ipc.NONCE_ENV: "a" * 64}) == (pipe, b"\xaa" * 32)
    for wrong in ("\\\\remote\\pipe\\og-collection-" + "1" * 32, pipe + "x", "C:/pipe", pipe.upper()):
        with pytest.raises(ipc.ConnectionProtocolError) as error:
            ipc.connection_environment({ipc.PIPE_ENV: wrong, ipc.NONCE_ENV: "a" * 64})
        assert "a" * 64 not in str(error.value)
    for wrong in (None, "", "a" * 63, "A" * 64, "g" * 64, b"a" * 64):
        with pytest.raises(ipc.ConnectionProtocolError):
            ipc.connection_environment({ipc.PIPE_ENV: pipe, ipc.NONCE_ENV: wrong})


def test_byte_helpers_never_use_pickle_methods():
    class BytesOnly:
        def __init__(self): self.raw = None
        def send(self, *_args): raise AssertionError("pickle send")
        def recv(self, *_args): raise AssertionError("pickle recv")
        def send_bytes(self, raw): self.raw = raw
        def poll(self, _timeout): return True
        def recv_bytes(self, maximum):
            assert maximum == 65536
            return self.raw
    connection = BytesOnly()
    ipc.send_message(connection, {"v": 1, "t": "ready"})
    assert ipc.receive_message(connection, timeout=1) == {"v": 1, "t": "ready"}


def test_receive_timeout_and_cancel_are_bounded():
    class Waiting:
        def poll(self, _timeout): return False
        def recv_bytes(self, _maximum): raise AssertionError("read before ready")
    started = time.monotonic()
    with pytest.raises(ipc.ConnectionProtocolError, match="超时"):
        ipc.receive_message(Waiting(), timeout=0.01)
    assert time.monotonic() - started < 0.5
    with pytest.raises(ipc.ConnectionCancelled):
        ipc.receive_message(Waiting(), timeout=1, cancel=lambda: True)


def test_handshake_failure_closes_exact_original_connection(monkeypatch):
    import multiprocessing.connection as connection_module
    class Original:
        closed = False
        def close(self): self.closed = True
    original = Original()
    monkeypatch.setattr(ipc, "_new_pipe_connection", lambda *_args: original)
    def reject(*_args): raise ValueError("do not publish test secret")
    monkeypatch.setattr(connection_module, "answer_challenge", reject)
    environment = {ipc.PIPE_ENV: "\\\\.\\pipe\\og-collection-" + "1" * 32, ipc.NONCE_ENV: "2" * 64}
    with pytest.raises(ipc.ConnectionProtocolError) as error:
        ipc.open_client_from_environment(environ=environment)
    assert original.closed is True
    assert "test secret" not in str(error.value)
    assert "2" * 64 not in str(error.value)


def test_server_authentication_failure_and_cancel_close_original_handle(monkeypatch):
    import multiprocessing.connection as connection_module
    class Original:
        closed = False
        def close(self): self.closed = True
    original = Original()
    def reject(*_args): raise ValueError("private test authentication detail")
    monkeypatch.setattr(connection_module, "deliver_challenge", reject)
    with pytest.raises(ipc.ConnectionProtocolError) as error:
        ipc.authenticate_server(original, b"x" * 32)
    assert original.closed is True
    assert "private test" not in str(error.value)
    original = Original()
    monkeypatch.setattr(connection_module, "deliver_challenge", lambda conn, _key: conn.send_bytes(b"test"))
    with pytest.raises(ipc.ConnectionCancelled):
        ipc.authenticate_server(original, b"x" * 32, cancel=lambda: True)
    assert original.closed is True


def test_stop_listener_is_idempotent_for_already_stopped_accept_thread():
    import threading
    class Closed:
        calls = 0
        def close(self): self.calls += 1
        @property
        def address(self): raise AssertionError("closed listener address must not be read")
    listener = Closed()
    thread = threading.Thread(target=lambda: None)
    stop = threading.Event()
    ipc.stop_accept_listener(listener, thread, stop)
    assert stop.is_set() and listener.calls == 1


def _start_server(tmp_path, mode):
    pipe = "\\\\.\\pipe\\og-collection-" + uuid.uuid4().hex
    env = dict(os.environ, OG_IPC_TEST_PIPE=pipe, OG_IPC_TEST_NONCE="ab" * 32,
               OG_IPC_TEST_MODE=mode, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    stdout = (tmp_path / (mode + ".stdout")).open("wb")
    stderr = (tmp_path / (mode + ".stderr")).open("wb")
    process = subprocess.Popen([sys.executable, "-s", "-B", "-X", "utf8", str(Path(__file__).resolve()),
                                "--private-pipe-test-server"], env=env, stdout=stdout, stderr=stderr,
                               stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    stdout.close(); stderr.close()
    ready = tmp_path / (mode + ".stdout")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if b"READY" in ready.read_bytes():
            return process, {ipc.PIPE_ENV: pipe, ipc.NONCE_ENV: "ab" * 32}
        if process.poll() is not None:
            raise AssertionError((mode, process.returncode, ready.read_bytes(),
                                  (tmp_path / (mode + ".stderr")).read_bytes()))
        time.sleep(0.01)
    process.kill(); process.wait(timeout=3)
    raise AssertionError("private server startup timed out")


def _stop_server(process):
    if process.poll() is None:
        process.kill()
    process.wait(timeout=3)


@pytest.mark.skipif(os.name != "nt", reason="AF_PIPE is a Windows transport")
def test_real_stdlib_listener_hmac_and_json_roundtrip(tmp_path):
    process, environment = _start_server(tmp_path, "echo")
    connection = None
    try:
        connection = ipc.open_client_from_environment(environ=environment, timeout=2)
        ipc.send_message(connection, hello())
        assert ipc.receive_message(connection, timeout=2) == {"v": 1, "t": "ready"}
        ipc.send_message(connection, {"v": 1, "t": "claim"})
        assert ipc.receive_message(connection, timeout=2) == {"v": 1, "t": "claimed"}
        ipc.send_message(connection, {"v": 1, "t": "release", "published": False})
        assert ipc.receive_message(connection, timeout=2) == {"v": 1, "t": "released"}
        assert process.wait(timeout=3) == 0
    finally:
        if connection is not None: connection.close()
        _stop_server(process)


@pytest.mark.skipif(os.name != "nt", reason="AF_PIPE is a Windows transport")
def test_real_wrong_hmac_is_rejected_without_secret_diagnostics(tmp_path):
    process, environment = _start_server(tmp_path, "echo")
    environment[ipc.NONCE_ENV] = "cd" * 32
    try:
        with pytest.raises(ipc.ConnectionProtocolError) as error:
            ipc.open_client_from_environment(environ=environment, timeout=2)
        assert "cd" * 32 not in str(error.value)
        assert process.wait(timeout=3) == 42
    finally:
        _stop_server(process)


@pytest.mark.skipif(os.name != "nt", reason="AF_PIPE is a Windows transport")
def test_real_server_that_never_challenges_cannot_block_client(tmp_path):
    process, environment = _start_server(tmp_path, "stall")
    started = time.monotonic()
    try:
        with pytest.raises(ipc.ConnectionProtocolError, match="超时"):
            ipc.open_client_from_environment(environ=environment, timeout=0.2)
        assert time.monotonic() - started < 1
    finally:
        _stop_server(process)


@pytest.mark.skipif(os.name != "nt", reason="AF_PIPE is a Windows transport")
def test_real_bounded_server_is_compatible_with_standard_client(tmp_path):
    from multiprocessing.connection import Client
    process, environment = _start_server(tmp_path, "bounded-echo")
    connection = None
    try:
        address, authkey = ipc.connection_environment(environment)
        connection = Client(address, family="AF_PIPE", authkey=authkey)
        ipc.send_message(connection, hello())
        assert ipc.receive_message(connection, timeout=2) == {"v": 1, "t": "ready"}
        ipc.send_message(connection, {"v": 1, "t": "claim"})
        assert ipc.receive_message(connection, timeout=2) == {"v": 1, "t": "claimed"}
        ipc.send_message(connection, {"v": 1, "t": "release", "published": False})
        assert ipc.receive_message(connection, timeout=2) == {"v": 1, "t": "released"}
        assert process.wait(timeout=3) == 0
    finally:
        if connection is not None: connection.close()
        _stop_server(process)


@pytest.mark.skipif(os.name != "nt", reason="AF_PIPE is a Windows transport")
def test_real_auth_idle_client_times_out_and_server_closes_connection(tmp_path):
    process, environment = _start_server(tmp_path, "auth-idle")
    connection = None
    try:
        address, _authkey = ipc.connection_environment(environment)
        connection = ipc._new_pipe_connection(address, time.monotonic() + 2, None)
        assert process.wait(timeout=3) == 0
        assert b"AUTH_TIMEOUT_CLOSED" in (tmp_path / "auth-idle.stdout").read_bytes()
    finally:
        if connection is not None: connection.close()
        _stop_server(process)


@pytest.mark.skipif(os.name != "nt", reason="AF_PIPE is a Windows transport")
def test_real_close_alone_keeps_accept_blocked_but_wakeup_helper_joins(tmp_path):
    process, _environment = _start_server(tmp_path, "accept-close")
    try:
        assert process.wait(timeout=4) == 0
        data = (tmp_path / "accept-close.stdout").read_bytes()
        assert b"CLOSE_ALONE_BLOCKED" in data and b"ACCEPT_JOINED" in data
    finally:
        _stop_server(process)


def _server_main():
    from multiprocessing.connection import AuthenticationError, Listener
    mode = os.environ["OG_IPC_TEST_MODE"]
    key = bytes.fromhex(os.environ["OG_IPC_TEST_NONCE"])
    raw = mode in {"stall", "bounded-echo", "auth-idle", "accept-close"}
    with Listener(os.environ["OG_IPC_TEST_PIPE"], family="AF_PIPE", authkey=None if raw else key) as listener:
        print("READY", flush=True)
        if mode == "accept-close":
            import threading
            address = listener.address
            implementation = listener._listener
            first = implementation._handle_queue[0]
            stop = threading.Event()
            def accepting():
                accepted = listener.accept()
                accepted.close()
            thread = threading.Thread(target=accepting, name="owned-pipe-accept")
            thread.start()
            deadline = time.monotonic() + 2
            while implementation._handle_queue[0] == first and time.monotonic() < deadline:
                time.sleep(0.005)
            assert implementation._handle_queue[0] != first
            listener.close()
            thread.join(0.1)
            assert thread.is_alive()
            print("CLOSE_ALONE_BLOCKED", flush=True)
            ipc.stop_accept_listener(listener, thread, stop, address=address, timeout=2)
            assert not thread.is_alive() and stop.is_set()
            print("ACCEPT_JOINED", flush=True)
            return 0
        try:
            connection = listener.accept()
        except AuthenticationError:
            return 42
        with connection:
            if mode == "stall":
                time.sleep(2)
            elif mode == "auth-idle":
                try:
                    ipc.authenticate_server(connection, key, timeout=0.2)
                except ipc.ConnectionProtocolError:
                    assert connection.closed
                    print("AUTH_TIMEOUT_CLOSED", flush=True)
                else:
                    raise AssertionError("idle authentication unexpectedly succeeded")
            else:
                if mode == "bounded-echo":
                    ipc.authenticate_server(connection, key, timeout=2)
                assert ipc.receive_message(connection, timeout=2)["t"] == "hello"
                ipc.send_message(connection, {"v": 1, "t": "ready"})
                assert ipc.receive_message(connection, timeout=2) == {"v": 1, "t": "claim"}
                ipc.send_message(connection, {"v": 1, "t": "claimed"})
                assert ipc.receive_message(connection, timeout=2) == {"v": 1, "t": "release", "published": False}
                ipc.send_message(connection, {"v": 1, "t": "released"})
    return 0


if __name__ == "__main__":
    assert sys.argv[1:] == ["--private-pipe-test-server"]
    raise SystemExit(_server_main())
