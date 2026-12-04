"""Real isolated transport extension checks, never public sites or account files."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import os
from pathlib import Path
import shutil
import ssl
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from cozone import __version__
from cozone.core import aggregation_http as A
from cozone.core import media_transport as T
from tests.test_v027_media_transport import reply, server


@pytest.fixture
def loopback_transport(monkeypatch):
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


@pytest.mark.parametrize("agent", [None, True, 1, {}, [], b"agent", " ", "agent\r\nCookie: secret",
                                  "agent\n", "agent\tname", "agent\x00", "agent\x7f", "客户端", "x" * 513])
def test_bad_user_agent_cannot_spawn_or_contact_a_server(monkeypatch, agent):
    monkeypatch.setattr(T, "_run_owned", lambda *_a, **_k: pytest.fail("invalid User-Agent started a worker"))
    with pytest.raises(T.MediaTransportError, match="ASCII"):
        T.fetch_metadata("https://example.invalid/catalog", user_agent=agent)


def test_default_transport_request_shape_remains_unchanged(monkeypatch):
    requests = []

    def capture(request, **_kwargs):
        requests.append(request)
        return dict(url=request["url"], body=base64.b64encode(b"metadata").decode("ascii"),
                    content_type="text/plain", status=200, headers={}, body_truncated=False, total_bytes=8)

    monkeypatch.setattr(T, "_run_owned", capture)
    assert T.fetch_metadata("https://example.invalid/catalog").body == b"metadata"
    assert set(requests[0]) == {"operation", "url", "referer", "max_bytes", "io_timeout", "proxy"}
    assert "user_agent" not in requests[0]


def test_actual_metadata_user_agent_is_single_field_and_remains_anonymous(loopback_transport, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://ignored.invalid:9")
    agent = "OmniGrab/0.28.0 (https://contact.example.invalid/project)"
    with server(lambda h: reply(h, b'{"items": []}', mime="application/json",
                               headers=(("Set-Cookie", "never_replay=account"),))) as (url, seen):
        assert T.fetch_metadata(url, user_agent=agent).body == b'{"items": []}'
        assert T.fetch_metadata(url).body == b'{"items": []}'
    assert len(seen) == 2
    assert seen[0][1]["user-agent"] == agent
    assert seen[1][1]["user-agent"] == "COZONE-Media/0.27"
    for _path, headers in seen:
        assert not {"cookie", "authorization", "proxy-authorization"} & set(headers)


@pytest.mark.parametrize("operation,agent", [("metadata", "bad\r\nAuthorization: injected"),
                                            ("metadata", True), ("probe", "valid-agent"),
                                            ("download", "valid-agent")])
def test_actual_worker_rechecks_user_agent_before_network_or_file(operation, agent):
    with server(lambda h: reply(h, b"must not be requested", mime="text/plain")) as (url, seen):
        request = dict(operation=operation, url=url, referer="", max_bytes=1024, io_timeout=1, proxy=None,
                       user_agent=agent)
        with pytest.raises(T.MediaTransportError):
            T._run_owned(request, deadline=time.monotonic() + 5, allow_loopback=True)
        assert seen == []


def test_aggregation_default_names_actual_app_version_and_forwards_only_declared_parameters(monkeypatch):
    calls = []
    response = object()

    def fetch(url, **kwargs):
        calls.append((url, kwargs))
        return response

    monkeypatch.setattr(A, "fetch_metadata", fetch)
    cancel = threading.Event()
    assert A.fetch_document("https://example.invalid/catalog", referer="https://example.invalid/page",
                            cancel=cancel, timeout=7, max_bytes=17, proxy="http://127.0.0.1:9") is response
    assert calls == [("https://example.invalid/catalog", dict(referer="https://example.invalid/page", cancel=cancel,
                     timeout=7, max_bytes=17, proxy="http://127.0.0.1:9", user_agent=f"COZONE/{__version__}",
                     io_timeout=20.0))]
    with pytest.raises(TypeError):
        A.fetch_document("https://example.invalid/catalog", headers={"Cookie": "not allowed"})


@contextmanager
def _tls_server(route, context):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            seen.append(self.path)
            route(self)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://127.0.0.1:{httpd.server_port}", seen
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(3)
        assert not thread.is_alive()


def test_actual_tls_redirect_is_rejected_before_the_http_target_is_contacted(loopback_transport, monkeypatch, tmp_path):
    # Trust this generated local CA only in the disposable worker. Verification
    # and IP SAN checking remain enabled; no ignore-TLS setting is introduced.
    git = shutil.which("git")
    # the OpenSSL that belongs to the resolved git first: an "openssl" found on PATH may
    # live inside a WindowsApps package folder that cannot be spawned (MSIX ACL)
    candidates = []
    if git:
        git_root = Path(git).resolve().parent.parent
        candidates += [str(git_root / relative) for relative in ("usr/bin/openssl.exe", "mingw64/bin/openssl.exe")]
    candidates.append(shutil.which("openssl"))
    openssl = next((path for path in candidates if path and Path(path).is_file()), None)
    assert openssl, "The existing Git OpenSSL or an OpenSSL on PATH is required by this local fixture"
    certificate, key = tmp_path / "certificate.pem", tmp_path / "key.pem"
    process = subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                              "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                              "-keyout", str(key), "-out", str(certificate)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=15)
    assert process.returncode == 0, process.stderr.decode(errors="replace")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    root = Path(T.__file__).resolve().parents[2]
    code = (f"import sys, ssl\nsys.path.insert(0, {str(root)!r})\n"
            "from cozone.core import media_transport as transport\n"
            "original_context = ssl.create_default_context\n"
            f"transport._http.ssl.create_default_context = lambda: original_context(cafile={str(certificate)!r})\n"
            "raise SystemExit(transport.worker_main())\n")
    monkeypatch.setattr(T, "_worker_command", lambda: [sys.executable, "-I", "-B", "-X", "utf8", "-c", code])
    with server(lambda h: reply(h, b"never downgrade", mime="application/json")) as (target, target_seen):
        with _tls_server(lambda h: reply(h, b"", status=302, headers=(("Location", target + "/catalog"),)),
                         context) as (source, source_seen):
            with pytest.raises(T.MediaTransportError, match="降级"):
                A.fetch_document(source, timeout=10)
            assert source_seen == ["/"]
            assert target_seen == []


def test_validator_sees_complete_owned_bytes_only_after_child_and_handles_close(
        loopback_transport, destination, monkeypatch):
    payload = b"complete original payload" * 5000
    processes, requests, validated = [], [], []
    original_popen, original_run = T.subprocess.Popen, T._run_owned

    def popen(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        processes.append(process)
        return process

    def run(request, **kwargs):
        requests.append(request)
        return original_run(request, **kwargs)

    def validate(temporary):
        assert isinstance(temporary, Path) and temporary.parent == destination.parent
        assert temporary.name.endswith(".ogmedia") and temporary.read_bytes() == payload
        assert not destination.exists()
        assert processes and all(p.returncode == 0 for p in processes)
        assert all(getattr(getattr(p, "_handle", None), "closed", True) for p in processes)
        assert all(p.stdin.closed and p.stdout.closed for p in processes)
        validated.append(temporary)

    monkeypatch.setattr(T.subprocess, "Popen", popen)
    monkeypatch.setattr(T, "_run_owned", run)
    with server(lambda h: reply(h, payload, mime="audio/flac")) as (url, seen):
        result = T.download_to(url, destination, before_publish=validate)
    assert len(seen) == len(validated) == 1
    assert destination.read_bytes() == payload and result.sha256 == hashlib.sha256(payload).hexdigest()
    assert list(destination.parent.iterdir()) == [destination]
    assert "before_publish" not in requests[0] and "user_agent" not in requests[0]


def test_validator_typed_error_is_preserved_and_only_its_temp_is_removed(loopback_transport, destination):
    class InvalidFormatError(ValueError):
        pass

    rejected = InvalidFormatError("selected lossless source actually contains wrong bytes")
    sentinel = destination.parent / "keep-existing-file.bin"
    sentinel.write_bytes(b"preserve")

    def reject(temporary):
        assert temporary.read_bytes() == b"not lossless" and not destination.exists()
        raise rejected

    with server(lambda h: reply(h, b"not lossless", mime="audio/flac")) as (url, _seen):
        with pytest.raises(InvalidFormatError) as caught:
            T.download_to(url, destination, before_publish=reject)
    assert caught.value is rejected
    assert list(destination.parent.iterdir()) == [sentinel] and sentinel.read_bytes() == b"preserve"


def test_validation_return_value_does_not_replace_explicit_rejection_semantics(loopback_transport, destination):
    with server(lambda h: reply(h, b"bytes", mime="audio/flac")) as (url, _seen):
        result = T.download_to(url, destination, before_publish=lambda _path: False)
    assert result.path.read_bytes() == b"bytes"


def test_validation_cancellation_is_rechecked_before_any_final_file(loopback_transport, destination):
    canceled = threading.Event()

    def validate(temporary):
        assert temporary.read_bytes() == b"bytes" and not destination.exists()
        canceled.set()

    with server(lambda h: reply(h, b"bytes", mime="audio/flac")) as (url, _seen):
        with pytest.raises(T.MediaCancelled):
            T.download_to(url, destination, cancel=canceled, before_publish=validate)
    assert list(destination.parent.iterdir()) == []


def test_completed_validation_deadline_is_rechecked_before_any_final_file(loopback_transport, destination, monkeypatch):
    original_clock = time.monotonic
    validated = []

    def validate(temporary):
        assert temporary.read_bytes() == b"bytes" and not destination.exists()
        validated.append(True)
        monkeypatch.setattr(T.time, "monotonic", lambda: original_clock() + 100)

    with server(lambda h: reply(h, b"bytes", mime="audio/flac")) as (url, _seen):
        with pytest.raises(T.MediaTransportError, match="时限"):
            T.download_to(url, destination, timeout=20, before_publish=validate)
    assert validated == [True] and list(destination.parent.iterdir()) == []


@pytest.mark.parametrize("mutate", ["same-size", "size"])
def test_validator_cannot_mutate_bytes_and_publish_the_old_digest(loopback_transport, destination, mutate):
    def validate(temporary):
        temporary.write_bytes(b"other" if mutate == "same-size" else b"longer bytes")

    with server(lambda h: reply(h, b"bytes", mime="audio/flac")) as (url, _seen):
        with pytest.raises(T.MediaTransportError, match="改变"):
            T.download_to(url, destination, before_publish=validate)
    assert list(destination.parent.iterdir()) == []


def test_replaced_temp_is_never_published_or_removed_as_if_owned(loopback_transport, destination):
    replaced = []

    def validate(temporary):
        replacement = temporary.parent / "replacement-created-by-fixture.bin"
        replacement.write_bytes(b"other")
        os.replace(replacement, temporary)
        replaced.append(temporary)

    with server(lambda h: reply(h, b"bytes", mime="audio/flac")) as (url, _seen):
        with pytest.raises(T.MediaTransportError, match="身份"):
            T.download_to(url, destination, before_publish=validate)
    assert not destination.exists() and len(replaced) == 1
    assert list(destination.parent.iterdir()) == replaced
    assert replaced[0].read_bytes() == b"other", "foreign replacement must not be deleted"


@pytest.mark.parametrize("before_publish", [False, True, 1, "validator", {}])
def test_noncallable_validator_is_rejected_before_file_or_worker(monkeypatch, destination, before_publish):
    monkeypatch.setattr(T, "_run_owned", lambda *_a, **_k: pytest.fail("invalid validator started a worker"))
    with pytest.raises(TypeError, match="可调用"):
        T.download_to("https://example.invalid/track", destination, before_publish=before_publish)
    assert list(destination.parent.iterdir()) == []


def test_synthetic_windows_reparse_file_is_refused_before_validator_result_is_published(monkeypatch, destination):
    # Attribute fault injection exercises Windows' non-symlink reparse case.
    info = SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0x400, st_dev=1, st_ino=2, st_size=5)
    original = SimpleNamespace(st_dev=1, st_ino=2)
    monkeypatch.setattr(T, "_file_call", lambda *_a, **_k: info)
    with pytest.raises(T.MediaTransportError, match="身份"):
        result = dict(bytes_written=5, sha256=hashlib.sha256(b"bytes").hexdigest())
        T._verify_before_publish(destination, original, result, None, time.monotonic() + 5)
    assert not destination.exists()


def test_synthetic_reparse_attribute_is_rejected_before_validator_reads_completed_file(
        loopback_transport, monkeypatch, destination):
    original_file_call = T._file_call
    validated = []

    def file_call(operation, function, *args, **kwargs):
        info = original_file_call(operation, function, *args, **kwargs)
        path = getattr(function, "__self__", None)
        if (operation == "stat" and getattr(function, "__name__", "") == "lstat"
                and isinstance(path, Path) and path.name.endswith(".ogmedia")):
            return SimpleNamespace(st_mode=info.st_mode, st_dev=info.st_dev, st_ino=info.st_ino,
                                   st_size=info.st_size, st_file_attributes=0x400)
        return info

    monkeypatch.setattr(T, "_file_call", file_call)
    with server(lambda h: reply(h, b"bytes", mime="audio/flac")) as (url, seen):
        with pytest.raises(T.MediaTransportError, match="身份"):
            T.download_to(url, destination, before_publish=lambda path: validated.append(path))
    assert len(seen) == 1 and validated == [] and list(destination.parent.iterdir()) == []
