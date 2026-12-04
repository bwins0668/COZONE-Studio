"""Anonymous media transport against real loopback servers and owned worker processes."""
from __future__ import annotations

from contextlib import contextmanager
import errno
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from cozone.core import media_transport as T


@contextmanager
def server(route):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            seen.append((self.path, {key.lower(): value for key, value in self.headers.items()}))
            try:
                route(self)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}", seen
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(3)
        assert not thread.is_alive(), "owned fixture HTTP server did not stop"


def reply(handler, body=b"ok", *, status=200, mime="application/octet-stream", headers=()):
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Content-Type", mime)
    for key, value in headers:
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(body)


@pytest.fixture
def loopback_transport(monkeypatch):
    """Explicitly inject only the existing private fixture capability, never an env flag."""
    original = T._run_owned

    def fixture_run(request, **kwargs):
        kwargs["allow_loopback"] = True
        return original(request, **kwargs)

    monkeypatch.setattr(T, "_run_owned", fixture_run)


@pytest.fixture
def destination(tmp_path):
    folder = tmp_path / "only-this-test-output"
    folder.mkdir()
    return folder / "media.bin"


@pytest.mark.parametrize("url", [
    "file:///C:/Windows/win.ini", "ftp://example.invalid/a.mp3", "javascript:alert(1)",
    "http://user:password@example.invalid/a", "http://example.invalid\\@127.0.0.1/a",
    "http://example.invalid/a\r\nAuthorization: secret", "http://example.invalid:0/a",
])
def test_invalid_urls_are_refused_without_starting_a_worker(monkeypatch, url):
    monkeypatch.setattr(T, "_run_owned", lambda *_a, **_k: pytest.fail("invalid URL spawned a helper"))
    with pytest.raises(T.MediaTransportError):
        T.fetch_metadata(url)


def test_public_default_rejects_loopback_without_server_contact():
    with server(lambda h: reply(h)) as (url, seen):
        with pytest.raises(T.MediaTransportError):
            T.fetch_metadata(url, timeout=3)
        assert seen == []


def test_raw_input_pipe_retries_short_writes_without_losing_request_bytes(loopback_transport, monkeypatch):
    native_popen = T.subprocess.Popen
    writes = []

    class ShortWriter:
        def __init__(self, stream):
            self.stream = stream

        def __getattr__(self, key):
            return getattr(self.stream, key)

        def write(self, data):
            count = self.stream.write(data[:17])
            writes.append(count)
            return count

    def launch(*args, **kwargs):
        assert kwargs["bufsize"] == 0
        process = native_popen(*args, **kwargs)
        process.stdin = ShortWriter(process.stdin)
        return process

    monkeypatch.setattr(T.subprocess, "Popen", launch)
    body = b"complete request and response"
    with server(lambda h: reply(h, body, mime="text/plain")) as (url, seen):
        result = T.fetch_metadata(url)
        assert result.body == body and len(seen) == 1
    assert len(writes) > 1 and all(0 < count <= 17 for count in writes)


def test_metadata_is_anonymous_and_ignores_ambient_proxy(loopback_transport, monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://proxy-user:proxy-secret@192.0.2.1:9")
    payload = '<audio src="/song.mp3"></audio>'.encode()
    with server(lambda h: reply(h, payload, mime="text/html; charset=utf-8",
                               headers=(("Set-Cookie", "private_account=never_replay"),))) as (url, seen):
        first = T.fetch_metadata(url)
        second = T.fetch_metadata(url)
        assert first.url == second.url == url + "/"
        assert first.body == second.body == payload
        assert first.content_type.split(";", 1)[0] == "text/html"
        assert first.status == 200 and len(seen) == 2
        for _path, headers in seen:
            assert not {"cookie", "authorization", "proxy-authorization"} & set(headers)
        assert not {"set-cookie", "authorization", "cookie"} & {key.lower() for key in first.headers}


def test_cross_origin_redirect_does_not_forward_full_referer_or_credentials(loopback_transport):
    with server(lambda h: reply(h, b"audio-data", mime="audio/mpeg")) as (target, target_seen):
        with server(lambda h: reply(h, status=302, headers=(("Location", target + "/song?sig=media-token"),
                                                          ("Set-Cookie", "account=private")))) as (source, seen):
            result = T.fetch_metadata(source + "/redirect", referer=source + "/page?secret=page-token")
            assert result.url == target + "/song?sig=media-token"
            assert result.body == b"" and result.body_truncated and result.total_bytes == len(b"audio-data")
            assert len(seen) == len(target_seen) == 1
            assert "page-token" not in str(seen[0][1])
            assert not {"referer", "cookie", "authorization", "proxy-authorization"} & set(target_seen[0][1])


def test_redirect_to_private_address_is_denied_before_that_connection(loopback_transport):
    with server(lambda h: reply(h, status=302,
                               headers=(("Location", "http://169.254.169.254/private"),))) as (url, seen):
        with pytest.raises(T.MediaTransportError):
            T.fetch_metadata(url, timeout=3)
        assert len(seen) == 1


def test_redirect_loop_is_bounded(loopback_transport):
    with server(lambda h: reply(h, status=302, headers=(("Location", "/again"),))) as (url, seen):
        with pytest.raises(T.MediaTransportError):
            T.fetch_metadata(url)
        assert 1 <= len(seen) <= 6


def test_compressed_metadata_is_capped_after_decoding(loopback_transport):
    packed = gzip.compress(b"A" * 65536)
    with server(lambda h: reply(h, packed, mime="text/html",
                               headers=(("Content-Encoding", "gzip"),))) as (url, _seen):
        with pytest.raises(T.MediaTransportError):
            T.fetch_metadata(url, max_bytes=1024)


@pytest.mark.parametrize("max_bytes", [0, -1, True, 1.5])
def test_invalid_size_limit_is_refused_before_spawn(monkeypatch, max_bytes):
    monkeypatch.setattr(T, "_run_owned", lambda *_a, **_k: pytest.fail("invalid budget spawned a helper"))
    with pytest.raises((T.MediaTransportError, ValueError, TypeError)):
        T.fetch_metadata("https://example.invalid/a", max_bytes=max_bytes)


def test_stream_download_is_atomic_and_reports_actual_bytes(loopback_transport, destination):
    payload = bytes(range(256)) * 1024 + b"last-part"
    progress, charged = [], []

    def observe(downloaded, total):
        if downloaded < len(payload):
            assert not destination.exists(), "incomplete bytes became visible at final destination"
        progress.append((downloaded, total))

    def charge(size):
        assert not destination.exists(), "final destination appeared before a payload chunk was written"
        charged.append(size)

    with server(lambda h: reply(h, payload, mime="audio/mpeg")) as (url, _seen):
        result = T.download_to(url + "/audio", destination, on_progress=observe, budget_hook=charge)
    assert result.path == destination and result.url == url + "/audio"
    assert result.bytes_written == result.total_bytes == len(payload)
    assert result.sha256 == hashlib.sha256(payload).hexdigest()
    assert result.content_type.split(";", 1)[0] == "audio/mpeg"
    assert destination.read_bytes() == payload
    assert list(destination.parent.iterdir()) == [destination]
    assert progress and progress[-1] == (len(payload), len(payload))
    assert [row[0] for row in progress] == sorted(row[0] for row in progress)
    assert all(row[1] == len(payload) for row in progress)
    assert charged and all(type(size) is int and size > 0 for size in charged)
    assert sum(charged) == len(payload)


def test_oversized_declared_download_leaves_no_file(loopback_transport, destination):
    def large(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "audio/mpeg")
        handler.send_header("Content-Length", "99999999")
        handler.end_headers()
        handler.wfile.write(b"x" * 32)

    with server(large) as (url, _seen):
        with pytest.raises(T.MediaTransportError):
            T.download_to(url, destination, max_bytes=1024)
    assert not destination.exists() and list(destination.parent.iterdir()) == []


def test_unknown_length_download_enforces_streaming_cap(loopback_transport, destination):
    def chunked(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "audio/mpeg")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        chunk = b"x" * 16384
        for _ in range(8):
            handler.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            handler.wfile.flush()
        handler.wfile.write(b"0\r\n\r\n")

    with server(chunked) as (url, _seen):
        with pytest.raises(T.MediaTransportError):
            T.download_to(url, destination, max_bytes=30000)
    assert not destination.exists() and list(destination.parent.iterdir()) == []


def test_existing_destination_is_never_overwritten_or_requested(loopback_transport, destination):
    original = b"existing user file"
    destination.write_bytes(original)
    with server(lambda h: reply(h, b"replacement")) as (url, seen):
        with pytest.raises((T.MediaTransportError, FileExistsError)):
            T.download_to(url, destination)
        assert seen == []
    assert destination.read_bytes() == original and list(destination.parent.iterdir()) == [destination]


@pytest.mark.parametrize("callable_cancel", [False, True])
def test_pre_canceled_operation_creates_no_worker_or_file(monkeypatch, destination, callable_cancel):
    canceled = threading.Event()
    canceled.set()
    cancel = (lambda: True) if callable_cancel else canceled
    monkeypatch.setattr(
        T.subprocess, "Popen", lambda *_a, **_k: pytest.fail("pre-canceled operation spawned a helper"))
    with pytest.raises(T.MediaCancelled):
        T.download_to("https://example.invalid/audio", destination, cancel=cancel)
    assert not destination.exists() and list(destination.parent.iterdir()) == []


def test_cancel_mid_transfer_reaps_actual_child_and_removes_only_owned_temp(
        loopback_transport, destination, monkeypatch):
    cancel = threading.Event()
    processes = []
    original_popen = T.subprocess.Popen

    def observed_popen(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(T.subprocess, "Popen", observed_popen)
    sentinel = destination.parent / "keep-other-file.bin"
    sentinel.write_bytes(b"do not touch")

    def slow(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", str(32 * 65536))
        handler.end_headers()
        for _ in range(32):
            handler.wfile.write(b"x" * 65536)
            handler.wfile.flush()
            time.sleep(.01)

    def after_progress(downloaded, _total):
        if downloaded:
            cancel.set()

    with server(slow) as (url, _seen):
        with pytest.raises(T.MediaCancelled):
            T.download_to(url, destination, cancel=cancel, on_progress=after_progress)
    assert processes and all(process.returncode is not None for process in processes)
    for process in processes:
        assert getattr(getattr(process, "_handle", None), "closed", True), "original process handle remains open"
    assert not destination.exists()
    assert list(destination.parent.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"do not touch"


def test_response_validator_runs_before_payload_or_final_file(loopback_transport, destination):
    charged = []

    def reject(meta):
        assert meta.content_type.split(";", 1)[0] == "text/html" and meta.status == 200
        raise ValueError("synthetic HTML response is not selected audio")

    with server(lambda h: reply(h, b"<html>login/error</html>", mime="text/html")) as (url, _seen):
        with pytest.raises(ValueError, match="synthetic HTML"):
            T.download_to(url + "/pretend.mp3", destination, response_check=reject, budget_hook=charged.append)
    assert charged == [] and not destination.exists() and list(destination.parent.iterdir()) == []


def test_budget_exception_keeps_original_exception_and_cleans_temp(loopback_transport, destination):
    def stop_budget(_size):
        raise RuntimeError("synthetic budget cancellation")

    with server(lambda h: reply(h, b"x" * 65536)) as (url, _seen):
        with pytest.raises(RuntimeError, match="synthetic budget"):
            T.download_to(url, destination, budget_hook=stop_budget)
    assert not destination.exists() and list(destination.parent.iterdir()) == []


def test_deadline_terminates_a_blocked_body_read(loopback_transport, destination, monkeypatch):
    processes = []
    release_handler = threading.Event()
    original_popen = T.subprocess.Popen

    def observed_popen(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(T.subprocess, "Popen", observed_popen)

    def blocked(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", "100")
        handler.end_headers()
        handler.wfile.flush()
        release_handler.wait(2)

    with server(blocked) as (url, _seen):
        started = time.monotonic()
        try:
            with pytest.raises(T.MediaTransportError):
                T.download_to(url, destination, timeout=.5, io_timeout=3)
        finally:
            release_handler.set()
        assert time.monotonic() - started < 2
    assert processes and all(process.returncode is not None for process in processes)
    assert not destination.exists() and list(destination.parent.iterdir()) == []


@pytest.mark.parametrize("mime", ["audio/mpeg", "video/mp4", "image/png", "application/pdf", "application/epub+zip"])
def test_large_media_metadata_returns_headers_without_reading_payload(loopback_transport, mime):
    release_handler = threading.Event()
    declared = 10 * 1024 * 1024 * 1024

    def header_only(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", str(declared))
        handler.send_header("Content-Type", mime)
        handler.end_headers()
        handler.wfile.flush()
        release_handler.wait(2)

    with server(header_only) as (url, _seen):
        try:
            result = T.fetch_metadata(url, max_bytes=128, timeout=1.5)
        finally:
            release_handler.set()
    assert result.body == b"" and result.body_truncated is True
    assert result.total_bytes == declared and result.content_type == mime and result.status == 200


def test_probe_returns_only_prefix_without_waiting_for_rest_of_large_body(loopback_transport):
    release_handler = threading.Event()
    prefix = b"ID3" + b"\x00" * 4093
    declared = 64 * 1024 * 1024

    def partial(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", str(declared))
        handler.send_header("Content-Type", "audio/mpeg")
        handler.send_header("Set-Cookie", "secret=never-save")
        handler.end_headers()
        handler.wfile.write(prefix)
        handler.wfile.flush()
        release_handler.wait(2)

    with server(partial) as (url, _seen):
        try:
            result = T.probe_media(url, timeout=1.5)
        finally:
            release_handler.set()
    assert result.prefix == prefix and len(result.prefix) == 4096
    assert result.total_bytes == declared and result.status == 200 and result.content_type == "audio/mpeg"
    assert "set-cookie" not in result.headers


@pytest.mark.parametrize("proxy", [
    "socks5h://127.0.0.1:9050", "http://proxy.invalid:8080", "http://192.0.2.1:8080", "https://127.0.0.1:8080",
])
def test_unsupported_proxy_is_refused_before_worker(monkeypatch, proxy):
    monkeypatch.setattr(T, "_run_owned", lambda *_a, **_k: pytest.fail("invalid proxy spawned a helper"))
    with pytest.raises(T.MediaTransportError):
        T.fetch_metadata("https://example.invalid/audio", proxy=proxy)


def test_explicit_local_http_proxy_is_used_with_proxy_only_auth(loopback_transport):
    payload = b"response from explicitly selected fixture proxy"
    with server(lambda h: reply(h, payload, mime="text/plain")) as (proxy, seen):
        proxy_with_auth = proxy.replace("http://", "http://proxy-user:proxy-password@")
        result = T.fetch_metadata("http://127.0.0.1:9/proxy-fixture", proxy=proxy_with_auth)
    assert result.body == payload and len(seen) == 1
    request_target, headers = seen[0]
    assert request_target == "http://127.0.0.1:9/proxy-fixture"
    assert headers["host"] == "127.0.0.1:9" and headers["proxy-authorization"].startswith("Basic ")
    assert not {"cookie", "authorization"} & set(headers)
    assert not {"cookie", "set-cookie", "authorization", "proxy-authorization"} & set(result.headers)


def test_cancel_interrupts_owned_helper_that_never_reads_initial_request(monkeypatch, destination):
    monkeypatch.setattr(T, "_worker_command", lambda: [
        sys.executable, "-I", "-B", "-c", "import time; time.sleep(3)"])
    cancel = threading.Event()
    timer = threading.Timer(.1, cancel.set)
    failure = None
    timer.start()
    started = time.monotonic()
    try:
        T.download_to("https://example.invalid/" + "a" * 7800, destination, cancel=cancel, timeout=1)
    except Exception as error:  # The original type and elapsed time are both meaningful cancellation evidence.
        failure = error
    finally:
        timer.cancel()
        timer.join(2)
    elapsed = time.monotonic() - started
    assert elapsed < 2, f"cancel did not interrupt initial pipe write ({elapsed:.3f}s, {type(failure).__name__})"
    assert isinstance(failure, T.MediaCancelled), type(failure).__name__
    assert not destination.exists() and list(destination.parent.iterdir()) == []


def _patched_actual_worker(monkeypatch, patch):
    root = Path(T.__file__).resolve().parents[2]
    code = (f"import sys, errno\nsys.path.insert(0, {str(root)!r})\n"
            "from cozone.core import media_transport as transport\n" + patch
            + "\nraise SystemExit(transport.worker_main())\n")
    monkeypatch.setattr(T, "_worker_command", lambda: [sys.executable, "-I", "-B", "-X", "utf8", "-c", code])


@pytest.mark.parametrize("fault_errno,local", [(errno.ENOSPC, "disk"), (errno.EACCES, "root")])
def test_actual_worker_fsync_failures_are_structured_local_errors(
        loopback_transport, destination, monkeypatch, fault_errno, local):
    _patched_actual_worker(monkeypatch,
        f"def fail_fsync(_fd):\n    raise OSError({fault_errno}, 'synthetic filesystem failure during fsync')\n"
        "transport.os.fsync = fail_fsync\n")
    payload = b"real transferred bytes"
    progress = []
    with server(lambda h: reply(h, payload, mime="audio/mpeg")) as (url, seen):
        with pytest.raises(T.MediaTransportError) as caught:
            T.download_to(url, destination, on_progress=lambda size, _total: progress.append(size))
    assert len(seen) == 1 and progress and progress[-1] == len(payload)
    assert getattr(caught.value, "local", None) == local
    assert getattr(caught.value, "operation", None) == "fsync"
    assert getattr(caught.value, "errno", None) == fault_errno
    assert hasattr(caught.value, "winerror")
    assert not destination.exists() and list(destination.parent.iterdir()) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows original process-handle close contract")
@pytest.mark.parametrize("request_fails", [False, True])
def test_actual_handle_close_failure_has_typed_cleanup_ownership(loopback_transport, monkeypatch, request_fails):
    monkeypatch.setattr(T, "_SLOTS", threading.BoundedSemaphore(2))
    monkeypatch.setattr(T, "_CONTAINMENT_FAULT", threading.Event())
    monkeypatch.setattr(T, "_RETAINED_CLEANUPS", [], raising=False)
    processes, original_handles = [], []
    original_popen = T.subprocess.Popen

    class CloseThenFail(int):
        def __new__(cls, original):
            value = int.__new__(cls, int(original))
            value.original = original
            return value

        @property
        def closed(self):
            return self.original.closed

        def Close(self):  # noqa: N802
            self.original.Close()
            raise OSError(errno.EIO, "synthetic failure after actual original handle close")

    def observed_popen(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        original_handles.append(process._handle)
        process._handle = CloseThenFail(process._handle)
        processes.append(process)
        return process

    monkeypatch.setattr(T.subprocess, "Popen", observed_popen)
    failure = None

    def metadata_reply(handler):
        reply(handler, b"metadata", mime="text/plain", status=404 if request_fails else 200)

    with server(metadata_reply) as (url, seen):
        try:
            T.fetch_metadata(url)
        except BaseException as error:
            failure = error
    assert processes and all(process.returncode is not None for process in processes)
    assert len(seen) == 1
    assert all(handle.closed for handle in original_handles), "fault injection must still physically close handles"
    assert failure is not None and getattr(failure, "cleanup_uncertain", False) is True
    ownership = getattr(failure, "ownership", None)
    assert isinstance(ownership, dict) and ownership.get("process") is processes[-1]
    assert isinstance(ownership.get("original_error"), OSError)
    assert ownership["original_error"].errno == errno.EIO
    assert "operation_error" in ownership
    if request_fails:
        assert isinstance(ownership["operation_error"], T.MediaTransportError)
        assert not getattr(ownership["operation_error"], "cleanup_uncertain", False)
    else:
        assert ownership["operation_error"] is None
    assert any(item is ownership or getattr(item, "ownership", None) is ownership for item in T._RETAINED_CLEANUPS)
    assert T._CONTAINMENT_FAULT.is_set()


def test_parent_create_failure_is_structured_and_does_not_start_network(loopback_transport, destination, monkeypatch):
    original_mkstemp = T.tempfile.mkstemp

    def deny_only_our_temp(*args, **kwargs):
        if Path(kwargs.get("dir", ".")) == destination.parent:
            raise PermissionError(errno.EACCES, "synthetic media temp creation denial")
        return original_mkstemp(*args, **kwargs)

    monkeypatch.setattr(T.tempfile, "mkstemp", deny_only_our_temp)
    with server(lambda h: reply(h, b"not requested")) as (url, seen):
        with pytest.raises(T.MediaTransportError) as caught:
            T.download_to(url, destination)
        assert seen == []
    assert getattr(caught.value, "local", None) == "root"
    assert getattr(caught.value, "operation", None) == "create"
    assert getattr(caught.value, "errno", None) == errno.EACCES
    assert not destination.exists() and list(destination.parent.iterdir()) == []


def test_parent_publish_failure_is_structured_after_real_transfer(loopback_transport, destination, monkeypatch):
    original_rename = T.os.rename
    payload = b"fully transferred media before publication failure"
    progress = []

    def deny_only_this_publication(source, target, *args, **kwargs):
        if Path(target) == destination:
            raise PermissionError(errno.EACCES, "synthetic media final rename denial")
        return original_rename(source, target, *args, **kwargs)

    monkeypatch.setattr(T.os, "rename", deny_only_this_publication)
    with server(lambda h: reply(h, payload, mime="audio/mpeg")) as (url, seen):
        with pytest.raises(T.MediaTransportError) as caught:
            T.download_to(url, destination, on_progress=lambda size, _total: progress.append(size))
    assert len(seen) == 1 and progress and progress[-1] == len(payload)
    assert getattr(caught.value, "local", None) == "root"
    assert getattr(caught.value, "operation", None) == "publish"
    assert getattr(caught.value, "errno", None) == errno.EACCES
    assert not destination.exists() and list(destination.parent.iterdir()) == []


def test_network_prefix_read_oserror_even_enospc_is_not_a_local_disk_error(loopback_transport, monkeypatch):
    _patched_actual_worker(monkeypatch,
        "def fail_network_read(*args, **kwargs):\n    raise OSError(errno.ENOSPC, 'synthetic network read fault')\n"
        "transport._read_prefix = fail_network_read\n")
    with server(lambda h: reply(h, b"ID3" + b"x" * 5000, mime="audio/mpeg")) as (url, seen):
        with pytest.raises(T.MediaTransportError) as caught:
            T.probe_media(url)
    assert len(seen) == 1
    assert getattr(caught.value, "local", None) not in ("disk", "root")


@pytest.mark.skipif(os.name != "nt", reason="Windows original process-handle close contract")
def test_latched_cleanup_fault_does_not_allocate_or_reassign_another_file(loopback_transport, destination, monkeypatch):
    monkeypatch.setattr(T, "_SLOTS", threading.BoundedSemaphore(2))
    monkeypatch.setattr(T, "_CONTAINMENT_FAULT", threading.Event())
    monkeypatch.setattr(T, "_RETAINED_CLEANUPS", [], raising=False)
    processes, original_handles = [], []
    original_popen = T.subprocess.Popen

    class CloseThenFail(int):
        def __new__(cls, original):
            value = int.__new__(cls, int(original))
            value.original = original
            return value

        @property
        def closed(self):
            return self.original.closed

        def Close(self):  # noqa: N802
            self.original.Close()
            raise OSError(errno.EIO, "synthetic failure after actual original handle close")

    def observed_popen(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        original_handles.append(process._handle)
        process._handle = CloseThenFail(process._handle)
        processes.append(process)
        return process

    monkeypatch.setattr(T.subprocess, "Popen", observed_popen)
    payload = b"retain only this first transfer while cleanup is uncertain"
    with server(lambda h: reply(h, payload, mime="audio/mpeg")) as (url, seen):
        with pytest.raises(T.MediaTransportError) as first:
            T.download_to(url + "/first", destination)
        assert getattr(first.value, "cleanup_uncertain", False) is True
        first_ownership = first.value.ownership
        temporary = Path(first_ownership["temporary"])
        identity = first_ownership["temp_identity"]
        assert temporary.read_bytes() == payload and not destination.exists()
        assert list(destination.parent.iterdir()) == [temporary]
        with pytest.raises(T.MediaTransportError) as second:
            T.download_to(url + "/second", destination.with_name("second.bin"))
        assert getattr(second.value, "cleanup_uncertain", False) is True
        assert len(seen) == len(processes) == 1 and all(handle.closed for handle in original_handles)
        assert first_ownership["temporary"] == temporary, "second fault-gated call reassigned first file ownership"
        assert first_ownership["temp_identity"] == identity
        assert second.value.ownership is not first_ownership, "fault-gated call reused mutable ownership dictionary"
        assert list(destination.parent.iterdir()) == [temporary], "fault gate allocated another empty temp file"
        assert temporary.read_bytes() == payload


def test_cold_worker_raw_binary_stdio_completes_real_download_and_ack(loopback_transport, destination, monkeypatch):
    _patched_actual_worker(monkeypatch, "sys.stdin = sys.stdin.buffer\nsys.stdout = sys.stdout.buffer\n")
    payload = b"real binary stdio with cumulative ACK flow\n" * 4096
    charged = []
    progress = []
    with server(lambda h: reply(h, payload, mime="audio/mpeg")) as (url, seen):
        result = T.download_to(url, destination, budget_hook=charged.append,
                               on_progress=lambda size, _total: progress.append(size))
    assert len(seen) == 1 and result.bytes_written == len(payload)
    assert destination.read_bytes() == payload and sum(charged) == len(payload)
    assert progress and progress[-1] == len(payload)
    assert result.sha256 == hashlib.sha256(payload).hexdigest()


def test_ordinary_cold_worker_cannot_enable_loopback_with_stdin_boolean():
    root = Path(T.__file__).resolve().parents[2]
    code = (f"import sys\nsys.path.insert(0, {str(root)!r})\n"
            "from cozone.core import media_transport as transport\n"
            "raise SystemExit(transport.worker_main())\n")
    with server(lambda h: reply(h, b"private loopback fixture", mime="text/plain")) as (url, seen):
        request = dict(operation="metadata", url=url, allow_loopback=True, timeout=2,
                       io_timeout=.5, max_bytes=1024, referer="", proxy=None)
        process = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code],
                                 input=(json.dumps(request) + "\n").encode(), capture_output=True, timeout=5)
        assert process.returncode != 0, f"unscoped worker accepted stdin capability and made {len(seen)} HTTP requests"
        assert seen == [], "unscoped worker contacted a loopback server"


def test_trusted_fixture_worker_with_wrong_environment_is_rejected_before_http(loopback_transport, monkeypatch):
    _patched_actual_worker(monkeypatch,
        "import os\nos.environ['APPDATA'] = os.environ['APPDATA'] + '-wrong-scope'\n")
    with server(lambda h: reply(h, b"not requested", mime="text/plain")) as (url, seen):
        with pytest.raises(T.MediaTransportError):
            T.fetch_metadata(url)
        assert seen == []


def test_fixture_request_nonce_is_consumed_once_in_real_cold_worker(loopback_transport, monkeypatch):
    _patched_actual_worker(monkeypatch,
        "import io, json\n"
        "raw = getattr(sys.stdin, 'buffer', sys.stdin).readline(65537)\n"
        "original_stdin, original_stdout = sys.stdin, sys.stdout\n"
        "outcomes = []\n"
        "for attempt in range(2):\n"
        "    sys.stdin, sys.stdout = io.BytesIO(raw), io.StringIO()\n"
        "    capture = sys.stdout\n"
        "    try:\n"
        "        status = transport.worker_main()\n"
        "    finally:\n"
        "        sys.stdin, sys.stdout = original_stdin, original_stdout\n"
        "    outcomes.append((status, capture.getvalue()))\n"
        "if outcomes[0][0] != 0 or outcomes[1][0] == 0:\n"
        "    transport._emit({'type': 'error', 'error': 'fixture request was not first-success/replay-denied'})\n"
        "    raise SystemExit(2)\n"
        "transport._emit(json.loads(outcomes[0][1]))\n"
        "raise SystemExit(0)\n")
    payload = b"exactly one authorized synthetic HTTP response"
    with server(lambda h: reply(h, payload, mime="text/plain")) as (url, seen):
        result = T.fetch_metadata(url)
        assert result.body == payload
        assert len(seen) == 1, "replayed request crossed the network boundary again"


def test_explicit_fixture_scope_uses_child_only_environment_and_public_api(monkeypatch):
    keys = ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")
    parent_before = {key: os.environ.get(key) for key in keys}
    payload = b"explicit fixture scope through the public API"
    with server(lambda h: reply(h, payload, mime="text/plain")) as (url, seen):
        # The trusted private fixture capability must mint child-only env itself.
        raw_result = T._run_owned(dict(operation="metadata", url=url, referer="", proxy=None,
                                       max_bytes=1024, io_timeout=3),
                                  deadline=time.monotonic() + 5, allow_loopback=True)
        assert raw_result["status"] == 200 and len(seen) == 1
        assert {key: os.environ.get(key) for key in keys} == parent_before
        # A native selfcheck already has the exact marker and six-env layout.
        # Simulate only that explicit setup, then prove the context changes none.
        lease = T._FixtureLease(None)
        try:
            with monkeypatch.context() as isolated_setup:
                for key, value in lease.environment.items():
                    isolated_setup.setenv(key, value)
                scoped_before = {key: os.environ.get(key) for key in keys}
                with T._fixture_loopback_scope(lease.root, only_origins=(url,)):
                    assert {key: os.environ.get(key) for key in keys} == scoped_before
                    result = T.fetch_metadata(url)
                    assert result.body == payload and len(seen) == 2
                    assert {key: os.environ.get(key) for key in keys} == scoped_before
                assert {key: os.environ.get(key) for key in keys} == scoped_before
        finally:
            lease.release()
    assert {key: os.environ.get(key) for key in keys} == parent_before
