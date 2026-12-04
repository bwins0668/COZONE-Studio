"""Owned file and VOD transfer acceptance, never a public-network diagnostic.

The caller has already validated the resource selfcheck's fresh sandbox. The
transport repeats that ownership check before granting a one-shot loopback
capability. No engine, worker command, pipe or payload is replaced here.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
from urllib.parse import urlsplit
import wave


def _pin(path):
    path = Path(path)
    raw = path.read_bytes()
    return {"path": str(path), "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}


def _pdf():
    objects = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Count 1/Kids[3 0 R]>>",
               b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 72 72]/Contents 4 0 R>>", b"<</Length 0>>\nstream\n\nendstream"]
    body, offsets = bytearray(b"%PDF-1.4\n"), [0]
    for number, value in enumerate(objects, 1):
        offsets.append(len(body))
        body.extend(str(number).encode() + b" 0 obj\n" + value + b"\nendobj\n")
    xref = len(body)
    body.extend(b"xref\n0 5\n0000000000 65535 f \n")
    for offset in offsets[1:]:
        body.extend(f"{offset:010} 00000 n \n".encode())
    body.extend(b"trailer\n<</Size 5/Root 1 0 R>>\nstartxref\n" + str(xref).encode() + b"\n%%EOF\n")
    return bytes(body)


def _wav():
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"".join(struct.pack("<h", round(6000 * math.sin(2 * math.pi * 440 * i / 8000)))
                                   for i in range(1600)))
    return output.getvalue()


@contextmanager
def _observe_processes():
    original = subprocess.Popen
    records = []

    def started(command, *args, **kwargs):
        process = original(command, *args, **kwargs)
        words = [os.fspath(word) for word in command] if isinstance(command, (tuple, list)) else [str(command)]
        handle = getattr(process, "_handle", None)
        records.append((process, words, int(handle) if handle is not None else 0))
        return process

    subprocess.Popen = started
    try:
        yield records
    finally:
        subprocess.Popen = original


def _process_receipts(records):
    result = []
    for process, command, handle in records:
        transport = "--media-transport-worker" in command or "cozone.core.media_transport" in command
        current_handle = getattr(process, "_handle", None)
        result.append({"pid": process.pid, "command": command, "transport": transport,
            "original_handle": handle, "exit": process.returncode, "reaped": process.returncode is not None,
            "handle_closed": current_handle is None or bool(getattr(current_handle, "closed", False)),
            "pipes": {name: {"present": getattr(process, name) is not None,
                "closed": getattr(process, name) is None or getattr(process, name).closed}
                for name in ("stdin", "stdout", "stderr")}})
    return result


def _local_ffmpeg(command, directory, purpose, calls):
    if any(str(word).lower().startswith(("http://", "https://")) for word in command):
        raise AssertionError("FFmpeg must receive only generated local files")
    output = directory / (purpose + ".stdout")
    error = directory / (purpose + ".stderr")
    process = None
    with output.open("xb") as stdout, error.open("xb") as stderr:
        try:
            process = subprocess.Popen(command, cwd=directory, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
                raise
        finally:
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait()
                handle = getattr(process, "_handle", None)
                if handle is not None and not getattr(handle, "closed", False):
                    handle.Close()
    record = {"purpose": purpose, "command": [str(word) for word in command], "exit": process.returncode,
              "stdout": _pin(output), "stderr": _pin(error)}
    calls.append(record)
    if process.returncode != 0 or error.stat().st_size:
        raise AssertionError("owned FFmpeg failed: " + error.read_text("utf-8", errors="replace")[-1000:])
    return output


def _frame_hashes(path):
    return [line.rsplit(b",", 1)[-1].strip().decode("ascii") for line in path.read_bytes().splitlines()
            if line and not line.startswith(b"#")]


def _run_selected(candidate, output, ffmpeg):
    from .events import Emitter, PREFIX
    from .media_admission import create_media_spec
    from .models import TaskOptions
    from .worker import run_worker

    stream = io.StringIO()
    spec = create_media_spec(candidate, str(output), selected=True,
                             options=TaskOptions(min_free_mb=0, dry_run=False), ffmpeg=str(ffmpeg))
    admitted_spec = spec.to_dict()
    emitted = run_worker(spec, Emitter(stream))
    events = [json.loads(line[len(PREFIX):]) for line in stream.getvalue().splitlines() if line.startswith(PREFIX)]
    (output.parent / (candidate.kind + "-worker-events.json")).write_text(
        json.dumps(events, ensure_ascii=False, indent=2), "utf-8")
    saved = [event for event in events if event.get("t") == "file" and event.get("status") == "ok"
             and not event.get("dry_run")]
    done = [event for event in events if event.get("t") == "done"]
    if (emitted.ok != 1 or emitted.skip or emitted.fail or emitted.incomplete or len(saved) != 1 or len(done) != 1
            or done[0].get("ok") != 1 or done[0].get("fail") != 0):
        raise AssertionError("selected production worker did not complete: "
                             + json.dumps(events, ensure_ascii=True)[-5000:])
    target = Path(saved[0]["path"])
    if not target.resolve().is_relative_to(output.resolve()) or not target.is_file():
        raise AssertionError("worker result escaped its owned output")
    return target, events, admitted_spec


def run_transfer_case(sandbox):
    """Run real public APIs against one exact, privately authorized fixture origin."""
    from . import media_transport
    from .errors import UnsupportedError
    from .media_admission import create_media_spec
    from .media_discovery import MediaCandidate
    import imageio_ffmpeg

    sandbox = Path(sandbox)
    # Fail before generating files, launching FFmpeg or binding a server if this
    # is not the already-markered, six-profile internal resource selfcheck.
    with media_transport._fixture_loopback_scope(sandbox):
        pass
    work = sandbox / "transfer-fixture"
    work.mkdir()
    fixtures = work / "source"
    fixtures.mkdir()
    hls = fixtures / "hls"
    hls.mkdir()
    output = work / "output"
    ffmpeg = Path(imageio_ffmpeg.get_ffmpeg_exe()).resolve(strict=True)
    payloads = {"audio.wav": ("audio", "audio/wav", _wav()),
        "paper.pdf": ("document", "application/pdf", _pdf()),
        "captions.vtt": ("subtitle", "text/vtt", b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nOwned caption\n")}
    routes = {}
    for name, (_kind, mime, body) in payloads.items():
        (fixtures / name).write_bytes(body)
        routes["/" + name] = (mime, fixtures / name)
    calls, files, requests = [], [], []
    server = thread = None
    with _observe_processes() as processes:
        generate = [str(ffmpeg), "-hide_banner", "-nostdin", "-loglevel", "error", "-n",
            "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10", "-t", "1.2", "-an", "-c:v", "libx264",
            "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "4", "-keyint_min", "4", "-sc_threshold", "0",
            "-f", "hls", "-hls_time", "0.4", "-hls_playlist_type", "vod", "-hls_segment_filename",
            str(hls / "segment%03d.ts"), str(hls / "index.m3u8")]
        _local_ffmpeg(generate, work, "generate-hls", calls)
        playlist = hls / "index.m3u8"
        segments = sorted(hls.glob("segment*.ts"))
        if len(segments) != 3:
            raise AssertionError("owned HLS fixture must have three segments")
        routes["/hls/index.m3u8"] = ("application/vnd.apple.mpegurl", playlist)
        for segment in segments:
            routes["/hls/" + segment.name] = ("video/mp2t", segment)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                route = routes.get(urlsplit(self.path).path)
                if route is None:
                    self.send_error(404)
                    return
                mime, target = route
                body = target.read_bytes()
                requests.append({"path": self.path, "bytes": len(body)})
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, name="owned-media-transfer-http", daemon=True)
        thread.start()
        origin = "http://127.0.0.1:" + str(server.server_port)
        rejected = False
        try:
            with media_transport._fixture_loopback_scope(sandbox, only_origins=(origin,)):
                for name, (kind, mime, _body) in payloads.items():
                    candidate = MediaCandidate(origin + "/" + name, kind, title="Owned " + name, mime=mime,
                        source_url=origin + "/owned-page", evidence=("owned-selfcheck:declared",))
                    try:
                        create_media_spec(candidate, str(output), selected=False)
                    except UnsupportedError:
                        rejected = True
                    target, events, admitted = _run_selected(candidate, output, ffmpeg)
                    files.append({"kind": kind, "candidate": candidate.to_dict(),
                                  "fixture": _pin(fixtures / name), "output": _pin(target), "events": events,
                                  "task_spec": admitted})
                candidate = MediaCandidate(origin + "/hls/index.m3u8", "hls", title="Owned finite VOD",
                    mime="application/vnd.apple.mpegurl", source_url=origin + "/owned-page",
                    evidence=("owned-selfcheck:manifest",))
                target, stream_events, admitted = _run_selected(candidate, output, ffmpeg)
                decode = [str(ffmpeg), "-v", "error", "-nostdin", "-protocol_whitelist", "file,pipe", "-i"]
                baseline = _local_ffmpeg(decode + [str(playlist), "-map", "0:v:0", "-f", "framemd5", "pipe:1"],
                                         work, "decode-fixture", calls)
                completed = _local_ffmpeg(decode + [str(target), "-map", "0:v:0", "-f", "framemd5", "pipe:1"],
                                          work, "decode-output", calls)
                stream = {"candidate": candidate.to_dict(), "playlist": _pin(playlist),
                    "segments": [_pin(path) for path in segments], "output": _pin(target),
                    "input_frame_hashes": _frame_hashes(baseline), "output_frame_hashes": _frame_hashes(completed),
                    "events": stream_events, "task_spec": admitted}
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
            (work / "http-requests.json").write_text(json.dumps(requests, indent=2), "utf-8")
            (work / "process-observations.json").write_text(json.dumps(_process_receipts(processes), indent=2), "utf-8")
    receipts = _process_receipts(processes)
    transport = [row for row in receipts if row["transport"]]
    frozen = bool(getattr(sys, "frozen", False))
    command_match = (lambda row: row["command"] == [sys.executable, "--media-transport-worker"]) if frozen else (
        lambda row: row["command"][0] == sys.executable and "cozone.core.media_transport" in row["command"])
    expected = {"direct_files": 3, "direct_hashes_match": True, "explicit_selection_required": True,
        "worker_tasks_ok": 4, "hls_segments": 3, "hls_frames_match": True, "transport_commands_match_runtime": True,
        "transport_processes_reaped": True, "transport_handles_closed": True, "transport_pipes_closed": True,
        "ffmpeg_local_only": True, "server_thread_stopped": True, "no_native_bt": True}
    actual = {"direct_files": len(files), "direct_hashes_match": all(
        row["fixture"]["bytes"] == row["output"]["bytes"] and row["fixture"]["sha256"] == row["output"]["sha256"]
        for row in files), "explicit_selection_required": rejected,
        "worker_tasks_ok": sum(any(event.get("t") == "done" and event.get("ok") == 1
                                   and event.get("fail") == 0 for event in row["events"]) for row in files) + int(
            any(event.get("t") == "done" and event.get("ok") == 1 and event.get("fail") == 0
                for event in stream["events"])),
        "hls_segments": len(stream["segments"]), "hls_frames_match": bool(stream["input_frame_hashes"]) and
            stream["input_frame_hashes"] == stream["output_frame_hashes"],
        "transport_commands_match_runtime": bool(transport) and all(command_match(row) for row in transport),
        "transport_processes_reaped": bool(transport) and all(row["reaped"] and row["exit"] == 0 for row in transport),
        "transport_handles_closed": bool(transport) and all(row["handle_closed"] for row in transport),
        "transport_pipes_closed": bool(transport) and all(
            all(pipe["closed"] for pipe in row["pipes"].values()) for row in transport),
        "ffmpeg_local_only": all(not any(str(word).lower().startswith(("http://", "https://"))
            for word in row["command"]) for row in receipts if not row["transport"]),
        "server_thread_stopped": not thread.is_alive(), "no_native_bt": not any(name in sys.modules for name in
            ("libtorrent", "cozone.engines.bt_engine", "cozone.engines.bt_session"))}
    if actual != expected:
        raise AssertionError("actual media transfer mismatch: " + json.dumps(actual, ensure_ascii=True))
    observations = {"work_directory": str(work), "origin": origin,
        "runtime": {"frozen": frozen, "executable": sys.executable, "stdin_type": type(sys.stdin).__name__,
                    "stdout_type": type(sys.stdout).__name__},
        "files": files, "stream": stream, "ffmpeg_calls": calls, "processes": receipts, "requests": requests,
        "fixture_scope_api": "_fixture_loopback_scope", "fixture_only_origins": [origin],
        "fixture_recipe": {"wav": "mono PCM16 little-endian; 8000Hz,1600 samples; round(6000*sin(2*pi*440*i/8000))",
            "pdf": "four-object owned empty-page PDF with exact xref offsets", "vtt": "owned one-second WEBVTT",
            "hls": "1.2s testsrc160x90 at10fps; x264 ultrafast GOP4; three 0.4s MPEGTS segments"},
        "futureverify_requires_payloads_for_transfer": True,
        "fixture_scope": "Actual selected worker, anonymous transport subprocesses and local FFmpeg; loopback only."}
    return expected, actual, observations
