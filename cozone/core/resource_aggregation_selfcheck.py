"""Finite music/book acceptance using only owned, synthetic loopback payloads.

The caller owns the resource selfcheck sandbox. Neither admission, the selected
worker, its anonymous transport subprocess nor publication validation is faked.
Source execution is reported as source; frozen execution must spawn this EXE.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
import io
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import threading
from urllib.parse import urlsplit
import wave
import zipfile

from .resource_media_transfer_selfcheck import (
    _observe_processes,
    _pdf,
    _pin,
    _process_receipts,
)

SCHEMA = "cozone-resource-aggregation-v028"
RATE = 96000
SAMPLES = 9600


def _bundled_ffmpeg():
    """Resolve only the packaged native binary, with no environment or probe."""
    from imageio_ffmpeg import binaries
    from imageio_ffmpeg._definitions import FNAME_PER_PLATFORM, get_platform

    name = FNAME_PER_PLATFORM.get(get_platform())
    if not name or Path(name).name != name:
        raise AssertionError("the installed imageio package has no binary for this platform")
    path = Path(resources.files(binaries).joinpath(name)).resolve(strict=True)
    if not stat.S_ISREG(path.stat().st_mode):
        raise AssertionError("the packaged FFmpeg is not a regular file")
    return path


def _local_ffmpeg(command, directory, purpose, calls):
    """Launch local fixture work with a child-only, bounded environment change."""
    if any(str(word).lower().startswith(("http://", "https://")) for word in command):
        raise AssertionError("FFmpeg must receive only generated local files")
    environment = {
        key: value for key, value in os.environ.items() if key.upper() not in {"FFREPORT", "IMAGEIO_FFMPEG_EXE"}
    }
    output = directory / (purpose + ".stdout")
    error = directory / (purpose + ".stderr")
    process = None
    with output.open("xb") as stdout, error.open("xb") as stderr:
        try:
            process = subprocess.Popen(
                command,
                cwd=directory,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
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
    calls.append(
        {
            "purpose": purpose,
            "command": [str(word) for word in command],
            "exit": process.returncode,
            "stdout": _pin(output),
            "stderr": _pin(error),
        }
    )
    if process.returncode != 0 or error.stat().st_size:
        raise AssertionError("owned FFmpeg failed: " + error.read_text("utf-8", errors="replace")[-1000:])
    return output


def _pcm24():
    # Deterministic full-width PCM. Nonzero low bytes distinguish this signal
    # from a 16-bit recording merely stored in a 24/32-bit container.
    return b"".join(
        (((index * 104729) % 0xE00001) - 0x700000).to_bytes(3, "little", signed=True) for index in range(SAMPLES)
    )


def _wave24():
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(3)
        stream.setframerate(RATE)
        stream.writeframes(_pcm24())
    return output.getvalue()


def _s32_pcm(packed):
    return b"".join(
        struct.pack("<i", int.from_bytes(packed[index : index + 3], "little", signed=True) << 8)
        for index in range(0, len(packed), 3)
    )


def _epub(*, broken_spine=False):
    container = (
        b'<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">'
        b'<rootfiles><rootfile full-path="OEBPS/content.opf" '
        b'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )
    opf = (
        b'<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">'
        b'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        b'<dc:identifier id="bookid">urn:cozone:owned-fixture</dc:identifier>'
        b"<dc:title>Owned fixture</dc:title><dc:language>en</dc:language>"
        b'<meta property="dcterms:modified">2020-01-01T00:00:00Z</meta></metadata>'
        b'<manifest><item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>'
        b'<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        b'</manifest><spine><itemref idref="' + (b"missing" if broken_spine else b"chapter") + b'"/></spine></package>'
    )
    chapter = (
        b'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Owned fixture</title></head>'
        b"<body><p>COZONE synthetic public-domain test text.</p></body></html>"
    )
    navigation = (
        b'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        b'<head><title>Contents</title></head><body><nav epub:type="toc" id="toc">'
        b'<ol><li><a href="chapter.xhtml">Owned chapter</a></li></ol></nav></body></html>'
    )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, body in (
            ("mimetype", b"application/epub+zip"),
            ("META-INF/container.xml", container),
            ("OEBPS/content.opf", opf),
            ("OEBPS/chapter.xhtml", chapter),
            ("OEBPS/nav.xhtml", navigation),
        ):
            info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED
            archive.writestr(info, body)
    return output.getvalue()


def _damaged_flac(body):
    """Keep all metadata and the first frame header, truncate its coded data."""
    if body[:4] != b"fLaC":
        raise AssertionError("fixture encoder did not create native FLAC")
    offset = 4
    while True:
        header = body[offset : offset + 4]
        if len(header) != 4:
            raise AssertionError("fixture metadata was truncated")
        offset += 4 + int.from_bytes(header[1:], "big")
        if header[0] & 128:
            break
    if len(body) - offset <= 64:
        raise AssertionError("fixture has no meaningful compressed frame data")
    return body[: offset + 32], offset


@contextmanager
def _server(work, payloads):
    fixtures = work / "source"
    fixtures.mkdir()
    routes, requests = {}, []
    for name, (mime, body) in payloads.items():
        path = fixtures / name
        path.write_bytes(body)
        routes["/" + name] = (mime, path)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            route = routes.get(urlsplit(self.path).path)
            if route is None:
                self.send_error(404)
                return
            mime, path = route
            body = path.read_bytes()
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
    thread = threading.Thread(target=server.serve_forever, name="owned-aggregation-http", daemon=True)
    thread.start()
    origin = "http://127.0.0.1:" + str(server.server_port)
    try:
        yield origin, fixtures, requests, thread
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        (work / "http-requests.json").write_text(json.dumps(requests, indent=2), "utf-8")


def _entry(kind, name, origin, path, mime, quality=None):
    from .aggregation_models import CatalogItem, DownloadOption

    extension = path.rsplit(".", 1)[-1]
    item = CatalogItem(
        "owned-selfcheck",
        name,
        kind,
        "Owned " + name,
        source_url=origin + "/catalog",
        formats=(extension,),
        license="CC0 synthetic test fixture",
        evidence=("owned-selfcheck:synthetic",),
    )
    option = DownloadOption(
        item.provider_id,
        item.item_id,
        "original-" + extension,
        url=origin + "/" + path,
        format=extension,
        mime=mime,
        quality=quality,
        availability="public",
        source_url=item.source_url,
        license=item.license,
        evidence=("owned-selfcheck:generated-file",),
    )
    return item, option


def _run_collection(item, option, output, ffmpeg, *, lossless_only, succeed):
    from .collection_admission import create_collection_spec
    from .events import Emitter, PREFIX
    from .models import TaskOptions
    from .worker import run_worker

    stream = io.StringIO()
    spec = create_collection_spec(
        item,
        option,
        str(output),
        selected=True,
        lossless_only=lossless_only,
        options=TaskOptions(min_free_mb=0, dry_run=False),
        ffmpeg=str(ffmpeg),
    )
    admitted = spec.to_dict()
    emitted = run_worker(spec, Emitter(stream))
    raw_events = stream.getvalue()
    events_path = output.parent / (output.name + "-worker-events.raw")
    events_path.write_text(raw_events, "utf-8")
    events = [json.loads(line[len(PREFIX) :]) for line in raw_events.splitlines() if line.startswith(PREFIX)]
    saved = [
        event
        for event in events
        if event.get("t") == "file" and event.get("status") == "ok" and not event.get("dry_run")
    ]
    done = [event for event in events if event.get("t") == "done"]
    outputs = sorted(path for path in output.rglob("*") if path.is_file()) if output.exists() else []
    if succeed:
        if (
            emitted.ok != 1
            or emitted.skip
            or emitted.fail
            or emitted.incomplete
            or len(saved) != 1
            or len(done) != 1
            or done[0].get("ok") != 1
            or done[0].get("fail") != 0
        ):
            raise AssertionError("collection worker did not complete: " + json.dumps(events)[-4000:])
        target = Path(saved[0]["path"]).resolve(strict=True)
        relative = target.relative_to(output.resolve())
        if relative.parts[0] != item.kind or len(outputs) != 1 or outputs[0].resolve() != target:
            raise AssertionError("collection output did not use its single fixed workspace root")
    else:
        target = None
        if (
            emitted.ok
            or emitted.skip
            or emitted.fail
            or saved
            or len(done) != 1
            or done[0].get("ok") != 0
            or done[0].get("fail") != 0
            or outputs
            or not any(event.get("t") == "error" and event.get("kind") == "unsupported" for event in events)
        ):
            raise AssertionError(
                "invalid collection was published or not explicitly rejected: " + json.dumps(events)[-4000:]
            )
    return {
        "item": item.to_dict(),
        "option": option.to_dict(),
        "task_spec": admitted,
        "events": events,
        "events_raw": _pin(events_path),
        "output_root": str(output),
        "output": _pin(target) if target is not None else None,
        "output_files": [_pin(path) for path in outputs],
    }


def _selection_refused(item, option, output):
    from .collection_admission import create_collection_spec
    from .errors import UnsupportedError

    try:
        create_collection_spec(item, option, str(output), selected=False)
    except UnsupportedError:
        return True
    return False


def _runtime():
    return {
        "frozen": bool(getattr(sys, "frozen", False)),
        "executable": sys.executable,
        "stdin_type": type(sys.stdin).__name__,
        "stdout_type": type(sys.stdout).__name__,
    }


def _process_facts(receipts):
    transport = [row for row in receipts if row["transport"]]
    frozen = bool(getattr(sys, "frozen", False))

    def matches(row):
        if frozen:
            return row["command"] == [sys.executable, "--media-transport-worker"]
        return row["command"][0] == sys.executable and "cozone.core.media_transport" in row["command"]

    return {
        "transport_commands_match_runtime": bool(transport) and all(matches(row) for row in transport),
        "transport_processes_reaped": bool(transport) and all(row["reaped"] and row["exit"] == 0 for row in transport),
        "transport_handles_closed": bool(transport) and all(row["handle_closed"] for row in transport),
        "transport_pipes_closed": bool(transport)
        and all(all(pipe["closed"] for pipe in row["pipes"].values()) for row in transport),
        "ffmpeg_local_only": all(
            not any(str(word).lower().startswith(("http://", "https://")) for word in row["command"])
            for row in receipts
            if not row["transport"]
        ),
    }


def _common_observations(work, origin, files, rejections, calls, receipts, requests):
    return {
        "schema": SCHEMA,
        "work_directory": str(work),
        "origin": origin,
        "runtime": _runtime(),
        "files": files,
        "rejections": rejections,
        "ffmpeg_calls": calls,
        "processes": receipts,
        "requests": requests,
        "fixture_scope_api": "_fixture_loopback_scope",
        "fixture_only_origins": [origin],
        "futureverify_requires_payloads_for_transfer": True,
        "fixture_scope": "Selected collections, real anonymous subprocess transport and local validation; loopback.",
    }


def _common_expected():
    return {
        "explicit_selection_required": True,
        "transport_commands_match_runtime": True,
        "transport_processes_reaped": True,
        "transport_handles_closed": True,
        "transport_pipes_closed": True,
        "ffmpeg_local_only": True,
        "server_thread_stopped": True,
    }


def run_music_case(sandbox):
    """Save real 24-bit FLAC unchanged; refuse unknown and damaged audio."""
    from . import media_transport
    from .audio_quality import inspect_audio_file

    sandbox = Path(sandbox)
    with media_transport._fixture_loopback_scope(sandbox):
        pass
    work = sandbox / "music-collection-fixture"
    work.mkdir()
    wav = work / "input-pcm24.wav"
    wav.write_bytes(_wave24())
    packed_pcm = work / "input.pcm24"
    packed_pcm.write_bytes(_pcm24())
    flac = work / "input24.flac"
    ffmpeg = _bundled_ffmpeg()
    calls, files, rejections = [], [], []
    with _observe_processes() as processes:
        _local_ffmpeg(
            [
                str(ffmpeg),
                "-nostdin",
                "-hide_banner",
                "-v",
                "error",
                "-n",
                "-i",
                str(wav),
                "-map",
                "0:a:0",
                "-c:a",
                "flac",
                "-sample_fmt",
                "s32",
                "-bits_per_raw_sample",
                "24",
                str(flac),
            ],
            work,
            "generate-flac24",
            calls,
        )
        quality = inspect_audio_file(flac)
        if not (
            quality.verified
            and quality.lossless is True
            and quality.codec == "flac"
            and quality.sample_rate == RATE
            and quality.bit_depth == 24
            and quality.channels == 1
        ):
            raise AssertionError("FLAC STREAMINFO did not prove actual fixture parameters: " + repr(quality))
        broken, frame_offset = _damaged_flac(flac.read_bytes())
        payloads = {
            "audio24.flac": ("audio/flac", flac.read_bytes()),
            "unknown.flac": ("audio/flac", b"fLaC\x80\x00\x00\x22" + b"\x00" * 66),
            "damaged.flac": ("audio/flac", broken),
        }
        with _server(work, payloads) as (origin, fixtures, requests, thread):
            with media_transport._fixture_loopback_scope(sandbox, only_origins=(origin,)):
                item, option = _entry("music", "audio24", origin, "audio24.flac", "audio/flac", quality)
                refused = _selection_refused(item, option, work / "output")
                saved = _run_collection(item, option, work / "output", ffmpeg, lossless_only=True, succeed=True)
                target = Path(saved["output"]["path"])
                decode = [str(ffmpeg), "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe", "-i"]
                baseline = work / "decoded-input.s32le"
                completed = work / "decoded-output.s32le"
                _local_ffmpeg(
                    decode + [str(flac), "-map", "0:a:0", "-c:a", "pcm_s32le", "-f", "s32le", "-n", str(baseline)],
                    work,
                    "decode-input-flac",
                    calls,
                )
                _local_ffmpeg(
                    decode + [str(target), "-map", "0:a:0", "-c:a", "pcm_s32le", "-f", "s32le", "-n", str(completed)],
                    work,
                    "decode-output-flac",
                    calls,
                )
                saved.update(
                    fixture=_pin(fixtures / "audio24.flac"),
                    input_quality=quality.to_dict(),
                    output_quality=inspect_audio_file(target).to_dict(),
                    input_decoded_pcm=_pin(baseline),
                    output_decoded_pcm=_pin(completed),
                )
                files.append(saved)
                for name in ("unknown", "damaged"):
                    item, option = _entry("music", name, origin, name + ".flac", "audio/flac", quality)
                    rejected = _run_collection(
                        item, option, work / ("rejected-" + name), ffmpeg, lossless_only=True, succeed=False
                    )
                    rejected.update(
                        reason=name,
                        fixture=_pin(fixtures / (name + ".flac")),
                        input_quality=inspect_audio_file(fixtures / (name + ".flac")).to_dict(),
                    )
                    rejections.append(rejected)
    receipts = _process_receipts(processes)
    (work / "process-observations.json").write_text(json.dumps(receipts, indent=2), "utf-8")
    pcm = _pcm24()
    expected_pcm = _s32_pcm(pcm)
    expected_pcm_sha = hashlib.sha256(expected_pcm).hexdigest()
    expected = dict(
        _common_expected(),
        files_saved=1,
        raw_hashes_match=True,
        fixed_workspace_root="music",
        verified_flac24=True,
        pcm_low_byte_nonzero=True,
        decoded_pcm_match=True,
        lossless_rejections=2,
        rejected_files_published=0,
        damaged_header_still_verified=True,
    )
    actual = dict(
        _process_facts(receipts),
        explicit_selection_required=refused,
        server_thread_stopped=not thread.is_alive(),
        files_saved=len(files),
        raw_hashes_match=files[0]["fixture"]["sha256"] == files[0]["output"]["sha256"],
        fixed_workspace_root=Path(files[0]["output"]["path"]).relative_to(Path(files[0]["output_root"])).parts[0],
        verified_flac24=all(
            row["output_quality"]["verified"]
            and row["output_quality"]["lossless"] is True
            and row["output_quality"]["bit_depth"] == 24
            and row["output_quality"]["sample_rate"] == RATE
            and row["output_quality"]["channels"] == 1
            for row in files
        ),
        pcm_low_byte_nonzero=any(pcm[::3]),
        decoded_pcm_match=(
            files[0]["input_decoded_pcm"]["sha256"] == files[0]["output_decoded_pcm"]["sha256"] == expected_pcm_sha
            and files[0]["input_decoded_pcm"]["bytes"] == files[0]["output_decoded_pcm"]["bytes"] == len(expected_pcm)
        ),
        lossless_rejections=len(rejections),
        rejected_files_published=sum(len(row["output_files"]) for row in rejections),
        damaged_header_still_verified=rejections[1]["input_quality"]["verified"] is True,
    )
    if actual != expected:
        raise AssertionError("music collection mismatch: " + json.dumps(actual))
    observations = _common_observations(work, origin, files, rejections, calls, receipts, requests)
    observations.update(
        pcm_input=_pin(wav),
        packed_pcm=_pin(packed_pcm),
        pcm_recipe={
            "sample_rate": RATE,
            "sample_count": SAMPLES,
            "channels": 1,
            "bit_depth": 24,
            "low_byte_nonzero_samples": sum(byte != 0 for byte in pcm[::3]),
            "packed_pcm_sha256": hashlib.sha256(pcm).hexdigest(),
            "packed_pcm_bytes": len(pcm),
            "expected_s32le_bytes": len(expected_pcm),
            "expected_s32le_sha256": expected_pcm_sha,
            "sample_formula": "((index*104729)%0xE00001)-0x700000; signed24 little-endian",
        },
        damaged_frame_offset=frame_offset,
        damaged_retained_frame_bytes=32,
        quality_limit="Header and full local decode verified; no claim about an original master or upsampling.",
    )
    return expected, actual, observations


def run_ebook_case(sandbox):
    """Save structurally valid EPUB/PDF; reject a broken spine and HTML."""
    from . import media_transport
    from .ebook_validation import validate_ebook_file

    sandbox = Path(sandbox)
    with media_transport._fixture_loopback_scope(sandbox):
        pass
    work = sandbox / "ebook-collection-fixture"
    work.mkdir()
    ffmpeg = _bundled_ffmpeg()
    payloads = {
        "book.epub": ("application/epub+zip", _epub()),
        "paper.pdf": ("application/pdf", _pdf()),
        "broken.epub": ("application/epub+zip", _epub(broken_spine=True)),
        "html.pdf": ("application/pdf", b"<!doctype html><html><body>Owned error page, not a PDF.</body></html>"),
    }
    files, rejections = [], []
    with _observe_processes() as processes:
        with _server(work, payloads) as (origin, fixtures, requests, thread):
            with media_transport._fixture_loopback_scope(sandbox, only_origins=(origin,)):
                refused = False
                for name in ("book.epub", "paper.pdf"):
                    mime = payloads[name][0]
                    item, option = _entry("ebooks", name, origin, name, mime)
                    refused = _selection_refused(item, option, work / "output") or refused
                    saved = _run_collection(
                        item,
                        option,
                        work / ("output-" + name.rsplit(".", 1)[1]),
                        ffmpeg,
                        lossless_only=False,
                        succeed=True,
                    )
                    saved.update(
                        fixture=_pin(fixtures / name),
                        input_structure=validate_ebook_file(fixtures / name, option.format),
                        output_structure=validate_ebook_file(Path(saved["output"]["path"]), option.format),
                    )
                    files.append(saved)
                for name in ("broken.epub", "html.pdf"):
                    item, option = _entry("ebooks", name, origin, name, payloads[name][0])
                    rejected = _run_collection(
                        item, option, work / ("rejected-" + name), ffmpeg, lossless_only=False, succeed=False
                    )
                    rejected.update(
                        reason="broken_spine" if name.endswith("epub") else "html_masquerade",
                        fixture=_pin(fixtures / name),
                    )
                    rejections.append(rejected)
    receipts = _process_receipts(processes)
    (work / "process-observations.json").write_text(json.dumps(receipts, indent=2), "utf-8")
    expected = dict(
        _common_expected(),
        files_saved=2,
        raw_hashes_match=True,
        fixed_workspace_root="ebooks",
        structures=[".epub", ".pdf"],
        invalid_payloads_rejected=2,
        rejected_files_published=0,
    )
    roots = [Path(row["output"]["path"]).relative_to(Path(row["output_root"])).parts[0] for row in files]
    actual = dict(
        _process_facts(receipts),
        explicit_selection_required=refused,
        server_thread_stopped=not thread.is_alive(),
        files_saved=len(files),
        raw_hashes_match=all(row["fixture"]["sha256"] == row["output"]["sha256"] for row in files),
        fixed_workspace_root=roots[0] if len(set(roots)) == 1 else "",
        structures=[row["output_structure"] for row in files],
        invalid_payloads_rejected=len(rejections),
        rejected_files_published=sum(len(row["output_files"]) for row in rejections),
    )
    if actual != expected:
        raise AssertionError("ebook collection mismatch: " + json.dumps(actual))
    observations = _common_observations(work, origin, files, rejections, [], receipts, requests)
    observations.update(
        fixture_recipe={
            "epub": "stored mimetype, OCF, OPF3 metadata/manifest/spine and packaged XHTML",
            "pdf": "four owned objects with exact xref offsets and EOF",
            "broken_spine": "OPF idref absent from manifest",
            "html_masquerade": "HTML content served as application/pdf",
        },
        structure_limit="Bounded structural admission, not a renderer or complete EPUB/PDF conformance proof.",
    )
    return expected, actual, observations


__all__ = ["run_music_case", "run_ebook_case"]
