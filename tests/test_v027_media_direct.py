"""Real anonymous file transfer with synthetic signatures, not codec-playback claims."""
from __future__ import annotations

import copy
from dataclasses import replace
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import socket
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from cozone.core.errors import DiskFullError, LocalError, TransientError, UnsupportedError
from cozone.core.events import Emitter, StopRequested
from cozone.core.media_admission import candidate_filename, candidate_from_spec, create_media_spec
from cozone.core.media_discovery import MediaCandidate
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core import media_transport
from cozone.engines import base, media_direct

MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + bytes(range(256)) * 256
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isommp42" + bytes(range(256)) * 256
M4A = b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00isommp42" + bytes(range(256)) * 64
FLAC = b"fLaC" + bytes(range(256)) * 128
PDF = b"%PDF-1.7\n1 0 obj\n<</Type/Catalog>>\nendobj\n%%EOF\n"
VTT = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nSynthetic caption\n"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 8
FILES = {
    "/audio.mp3": ("audio/mpeg", MP3), "/audio.m4a": ("audio/mp4", M4A),
    "/movie.mp4": ("video/mp4", MP4), "/captions.vtt": ("text/vtt", VTT),
    "/paper.pdf": ("application/pdf", PDF), "/picture.png": ("image/png", PNG),
    "/opaque": ("application/octet-stream", FLAC),
    "/html.mp3": ("audio/mpeg", b"<!doctype html><html>synthetic login</html>"),
    "/api.mp4": ("application/json", b'{"error":"synthetic refusal"}'),
    "/wrong.mp4": ("audio/mpeg", MP3),
    "/big.mp3": ("audio/mpeg", b"ID3" + b"\x00" * (2 * 1024 ** 2)),
    "/slow.mp3": ("audio/mpeg", b"ID3" + bytes(range(256)) * 4096),
    "/chunked.mp3": ("audio/mpeg", MP3 + MP3[:32768]),
}


def candidate(url="https://cdn.example/audio.m4a", kind="audio", **changes):
    return MediaCandidate(url, kind, evidence=("html:audio",), **changes)


def spec_for(value, out, options=None):
    return create_media_spec(value, str(out), selected=True, options=options)


@pytest.fixture(autouse=True)
def no_inherited_dry_run(monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)


@pytest.fixture
def http_media(monkeypatch):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append((self.path, dict(self.headers)))
            path = urlsplit(self.path).path
            if path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/audio.m4a")
                self.end_headers()
                return
            if path not in FILES:
                self.send_error(404)
                return
            mime, body = FILES[path]
            self.send_response(200)
            self.send_header("Content-Type", mime)
            if path == "/chunked.mp3":
                self.send_header("Transfer-Encoding", "chunked")
            else:
                self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Disposition", 'attachment; filename="../../unsafe.exe"')
            self.end_headers()
            try:
                for offset in range(0, len(body), 16384):
                    piece = body[offset:offset + 16384]
                    if path == "/chunked.mp3":
                        self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                    else:
                        self.wfile.write(piece)
                    self.wfile.flush()
                    if path == "/slow.mp3":
                        time.sleep(0.015)
                if path == "/chunked.mp3":
                    self.wfile.write(b"0\r\n\r\n")
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, name="explicit-media-fixture", daemon=True)
    thread.start()
    # The only loopback capability is injected in this test. The production
    # public APIs contain no environment switch that bypasses DNS/IP guards.
    real = media_transport._run_owned

    def own_loopback(request, **kwargs):
        return real(request, allow_loopback=True, **kwargs)

    monkeypatch.setattr(media_transport, "_run_owned", own_loopback)
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()


def run(spec, emitter=None):
    output = io.StringIO()
    em = emitter or Emitter(output)
    media_direct.MediaDirectEngine().run(spec, em)
    return em, [json.loads(line.removeprefix("@@OG ")) for line in output.getvalue().splitlines()]


@pytest.mark.parametrize("kind,path,mime,extension", [
    ("audio", "/audio.mp3", "audio/mpeg", ".mp3"),
    ("audio", "/audio.m4a", "audio/mp4", ".m4a"),
    ("video", "/movie.mp4", "video/mp4", ".mp4"),
    ("subtitle", "/captions.vtt", "text/vtt", ".vtt"),
    ("document", "/paper.pdf", "application/pdf", ".pdf"),
    ("image", "/picture.png", "image/png", ".png"),
    ("audio", "/opaque", "", ".flac"),
])
def test_actual_files_have_exact_payload_safe_name_and_real_progress(http_media, og_tmp, kind, path, mime, extension):
    origin, requests = http_media
    value = candidate(origin + path + "?signature=synthetic-token", kind, mime=mime,
                      title="../../CON", source_url=origin + "/private/page?secret=synthetic")
    task = spec_for(value, og_tmp / "chosen")
    before = copy.deepcopy(task.to_dict())
    em, events = run(task)
    files = [path for path in (og_tmp / "chosen").rglob("*") if path.is_file()]
    assert len(files) == 1 and files[0].suffix == extension
    assert files[0].read_bytes() == FILES[path][1]
    assert files[0].parent == (og_tmp / "chosen" / "sites" / "media").resolve()
    assert "signature" not in files[0].name and "unsafe" not in files[0].name
    assert em.ok == 1 and em.skip == em.fail == 0 and task.to_dict() == before
    assert any(row["t"] == "bytes" and row["done"] == len(FILES[path][1]) for row in events)
    assert not list((og_tmp / "chosen").rglob("*.ogmedia"))
    assert len(requests) == 2  # bounded type probe and the actual checked transfer
    for _, headers in requests:
        assert not {key.lower() for key in headers} & {"cookie", "authorization", "proxy-authorization"}
        assert headers.get("Referer") == origin + "/"
    assert "synthetic-token" not in json.dumps(events)


@pytest.mark.parametrize("field,value", [("version", True), ("version", 2), ("selected", 1), ("selected", False)])
def test_worker_rejects_tampered_intent_before_files_or_network(og_tmp, monkeypatch, field, value):
    task = spec_for(candidate(), og_tmp / "untouched")
    task.options.media[field] = value
    monkeypatch.setattr(Path, "mkdir", lambda *a, **k: pytest.fail("unexpected mkdir"))
    monkeypatch.setattr(media_transport, "probe_media", lambda *a, **k: pytest.fail("unexpected network"))
    with pytest.raises(UnsupportedError):
        media_direct.MediaDirectEngine().run(task, Emitter(io.StringIO()))


@pytest.mark.parametrize("change", ["url", "platform", "kind", "cookies"])
def test_worker_rechecks_original_identity_and_never_loads_cookie_files(og_tmp, change):
    task = spec_for(candidate(), og_tmp / "untouched")
    if change == "url":
        task.url += "?modified=1"
    elif change == "cookies":
        task.cookies = {"file": "C:/must-not-read/cookies.txt"}
    else:
        setattr(task, change, "youtube" if change == "platform" else "profile")
    with pytest.raises(UnsupportedError):
        candidate_from_spec(task)
    assert not (og_tmp / "untouched").exists()


@pytest.mark.parametrize("flag", ["drm", "live", "requires_resolution", "redacted"])
def test_untransferable_candidates_are_not_admitted(og_tmp, flag):
    with pytest.raises(UnsupportedError):
        spec_for(replace(candidate(), **{flag: True}), og_tmp / "untouched")
    assert not (og_tmp / "untouched").exists()


def test_explicit_selection_roundtrip_stream_contract_and_option_snapshot(og_tmp):
    value = candidate("https://cdn.example/movie.mpd?token=synthetic", "dash", requires_resolution=True)
    with pytest.raises(UnsupportedError):
        create_media_spec(value, str(og_tmp))
    options = TaskOptions(images=False, videos=False, audios=True, documents=True)
    task = spec_for(value, og_tmp, options)
    assert candidate_from_spec(TaskSpec.from_json(task.to_json()), allow_streams=True) == value
    assert candidate_filename(value).endswith(".mp4")
    assert options.media == {} and task.options is not options
    with pytest.raises(UnsupportedError):
        candidate_from_spec(task)


@pytest.mark.parametrize("kind,flag", [("image", "images"), ("video", "videos"), ("audio", "audios"),
                                       ("subtitle", "documents"), ("document", "documents")])
def test_media_kind_respects_user_selection(og_tmp, kind, flag):
    options = TaskOptions()
    setattr(options, flag, False)
    with pytest.raises(UnsupportedError):
        spec_for(candidate(kind=kind), og_tmp, options)


def test_dry_run_has_no_metadata_probe_no_stat_no_directory(og_tmp, monkeypatch):
    task = spec_for(candidate("https://cdn.example/opaque", "audio"), og_tmp / "not-created",
                    TaskOptions(dry_run=True))
    monkeypatch.setattr(media_transport, "probe_media", lambda *a, **k: pytest.fail("unexpected network"))
    monkeypatch.setattr(Path, "mkdir", lambda *a, **k: pytest.fail("unexpected mkdir"))
    monkeypatch.setattr(Path, "stat", lambda *a, **k: pytest.fail("unexpected stat"))
    em, events = run(task)
    assert em.ok == 1 and [row for row in events if row["t"] == "file"][0]["dry_run"]


@pytest.mark.parametrize("kind,path", [("audio", "/html.mp3"), ("video", "/api.mp4"), ("video", "/wrong.mp4")])
def test_wrong_or_html_responses_are_never_published(http_media, og_tmp, kind, path):
    origin, _ = http_media
    with pytest.raises(UnsupportedError):
        run(spec_for(candidate(origin + path, kind), og_tmp / "not-created"))
    assert not (og_tmp / "not-created").exists()


def test_existing_file_is_skipped_without_network_or_overwrite(og_tmp, monkeypatch):
    task = spec_for(candidate(), og_tmp / "chosen")
    target = media_direct.prepare_output(task, candidate(), create=True)
    target.write_bytes(b"existing-user-file")
    monkeypatch.setattr(media_transport, "probe_media", lambda *a, **k: pytest.fail("unexpected re-probe"))
    em, _ = run(task)
    assert em.skip == 1 and target.read_bytes() == b"existing-user-file"


def test_publish_race_preserves_other_file_and_emits_skip(http_media, og_tmp, monkeypatch):
    origin, _ = http_media
    task = spec_for(candidate(origin + "/audio.mp3"), og_tmp / "chosen")
    real = media_transport.download_to

    def raced(url, target, **kwargs):
        target.write_bytes(b"concurrent-writer")
        return real(url, target, **kwargs)

    monkeypatch.setattr(media_transport, "download_to", raced)
    em, _ = run(task)
    target = next(path for path in (og_tmp / "chosen").rglob("*") if path.is_file())
    assert em.skip == 1 and em.ok == 0 and target.read_bytes() == b"concurrent-writer"


def test_size_cap_and_reserve_never_publish_partial_success(http_media, og_tmp, monkeypatch):
    origin, _ = http_media
    em, _ = run(spec_for(candidate(origin + "/big.mp3"), og_tmp / "cap", TaskOptions(max_file_mb=1)))
    assert em.skip == 1 and not (og_tmp / "cap").exists()
    monkeypatch.setattr(media_direct, "free_space", lambda *_: (0, 1024 ** 3))
    with pytest.raises(DiskFullError):
        run(spec_for(candidate(origin + "/audio.mp3"), og_tmp / "reserve", TaskOptions(min_free_mb=1)))
    assert not any(path.is_file() for path in (og_tmp / "reserve").rglob("*"))


def test_global_budget_counts_each_actual_payload_byte_once(http_media, og_tmp, monkeypatch):
    origin, _ = http_media
    charged = []
    monkeypatch.setattr(media_direct, "active_budget", lambda: SimpleNamespace(throttle=charged.append))
    em, _ = run(spec_for(candidate(origin + "/audio.mp3"), og_tmp / "chosen"))
    assert em.ok == 1 and charged and sum(charged) == len(MP3)


def test_no_global_lease_still_honors_user_rate_limit(http_media, og_tmp, monkeypatch):
    origin, _ = http_media
    monkeypatch.setattr(media_direct, "active_budget", lambda: None)
    started = time.monotonic()
    em, _ = run(spec_for(candidate(origin + "/audio.mp3"), og_tmp / "chosen", TaskOptions(speed_limit_kb=32)))
    elapsed = time.monotonic() - started
    assert em.ok == 1 and elapsed >= 1.4


def test_control_cancellation_cleans_own_temporary_file(http_media, og_tmp):
    origin, _ = http_media

    class CancelOnBytes(Emitter):
        def bytes(self, name, done, total):
            super().bytes(name, done, total)
            if done:
                self.control.put({"op": "stop", "why": "cancel"})

    em = CancelOnBytes(io.StringIO())
    with pytest.raises(StopRequested):
        run(spec_for(candidate(origin + "/slow.mp3"), og_tmp / "chosen"), em)
    assert em.ok == 0
    assert not any(path.is_file() for path in (og_tmp / "chosen").rglob("*"))


@pytest.mark.parametrize("path,extra", [("/audio.mp3", 1), ("/chunked.mp3", 70000)])
def test_reserve_accounts_for_next_write_and_cached_payload_debt(http_media, og_tmp, monkeypatch, path, extra):
    origin, _ = http_media
    reserve = 1024 ** 2
    monkeypatch.setattr(media_direct, "free_space", lambda *_: (reserve + extra, 1024 ** 3))
    with pytest.raises(DiskFullError):
        run(spec_for(candidate(origin + path), og_tmp / "reserve", TaskOptions(min_free_mb=1)))
    assert not any(item.is_file() for item in (og_tmp / "reserve").rglob("*"))


def test_wire_omits_only_fragment_preserving_exact_signature_query(http_media, og_tmp):
    origin, requests = http_media
    value = candidate(origin + "/audio.m4a?b=2&a=%2f&b=3#t=4")
    em, _ = run(spec_for(value, og_tmp / "chosen"))
    assert em.ok == 1 and [path for path, _ in requests] == ["/audio.m4a?b=2&a=%2f&b=3"] * 2


@pytest.mark.parametrize("number,expected", [(errno.ENOSPC, "disk"), (errno.EACCES, "root")])
def test_actual_child_file_write_errors_keep_local_classification(http_media, og_tmp, monkeypatch, number, expected):
    origin, _ = http_media
    package = str(Path(__file__).resolve().parents[1])
    # Only the child writer's own new .ogmedia file fails. HTTP, prefix checks,
    # process ownership, IPC error transport and cleanup all remain production.
    script = r'''
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from cozone.core import media_transport
original = Path.open
class FailingWriter:
    def __init__(self, stream): self.stream = stream
    def __enter__(self): return self
    def __exit__(self, *args): self.stream.close()
    def __getattr__(self, name): return getattr(self.stream, name)
    def write(self, data): raise OSError(int(sys.argv[2]), 'synthetic-file-write-fault')
def opening(path, *args, **kwargs):
    stream = original(path, *args, **kwargs)
    return FailingWriter(stream) if args and args[0] == 'r+b' and path.suffix == '.ogmedia' else stream
Path.open = opening
raise SystemExit(media_transport.worker_main())
'''
    monkeypatch.setattr(media_transport, "_worker_command", lambda: [
        sys.executable, "-I", "-B", "-X", "utf8", "-c", script, package, str(number)])
    with pytest.raises(LocalError) as caught:
        run(spec_for(candidate(origin + "/audio.mp3"), og_tmp / "chosen"))
    assert caught.value.local == expected
    assert not any(path.is_file() for path in (og_tmp / "chosen").rglob("*"))


def test_real_connection_error_does_not_become_local_file_error(http_media, og_tmp):
    with socket.socket() as not_listening:
        not_listening.bind(("127.0.0.1", 0))
        port = not_listening.getsockname()[1]
        with pytest.raises(TransientError):
            run(spec_for(candidate(f"http://127.0.0.1:{port}/audio.mp3"), og_tmp / "not-created"))
    assert not (og_tmp / "not-created").exists()


@pytest.mark.parametrize("proxy", ["socks5://127.0.0.1:1234", "http://proxy.example:1234", "https://127.0.0.1:1234"])
def test_unsupported_proxy_never_falls_back_to_direct(og_tmp, proxy):
    with pytest.raises(UnsupportedError):
        create_media_spec(candidate(), str(og_tmp / "none"), selected=True, proxy=proxy)
    task = spec_for(candidate(), og_tmp / "none")
    task.proxy = proxy
    with pytest.raises(UnsupportedError):
        candidate_from_spec(task)
    assert not (og_tmp / "none").exists()


def test_explicit_proxy_is_used_for_probe_and_payload_without_direct_origin_contact(http_media, og_tmp):
    origin, origin_calls = http_media
    proxy_calls = []

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            proxy_calls.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(MP3)))
            self.end_headers()
            try:
                self.wfile.write(MP3)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    proxy = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    thread = threading.Thread(target=proxy.serve_forever, name="explicit-core-proxy-fixture", daemon=True)
    thread.start()
    try:
        endpoint = f"http://127.0.0.1:{proxy.server_port}"
        task = create_media_spec(candidate(origin + "/audio.mp3"), str(og_tmp / "chosen"),
                                 selected=True, proxy=endpoint)
        assert TaskSpec.from_json(task.to_json()).proxy == endpoint
        em, _ = run(task)
        assert em.ok == 1 and origin_calls == []
        assert proxy_calls == [origin + "/audio.mp3"] * 2
        output = next(path for path in (og_tmp / "chosen").rglob("*") if path.is_file())
        assert output.read_bytes() == MP3
    finally:
        proxy.shutdown()
        proxy.server_close()
        thread.join(5)
        assert not thread.is_alive()
