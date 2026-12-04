"""Full ALAC publication checks use only generated PCM and owned local payloads."""
from __future__ import annotations

from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import wave

import pytest

from cozone.core import audio_quality as A, collection_validation as V, media_transport as T
from cozone.core.collection_admission import create_collection_spec
from cozone.core.errors import TransientError, UnsupportedError
from cozone.core.events import Emitter, parse_line
from cozone.engines import base
from cozone.engines.media_direct import MediaDirectEngine
from tests.site_server import ffmpeg_exe
from tests.test_v028_collection_admission import pair


ROOT = Path(__file__).resolve().parents[1]


def _pin(path):
    raw = path.read_bytes()
    return dict(path=str(path), bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())


def _native(binary, args, evidence, records):
    environment = dict(os.environ)
    environment.pop("FFREPORT", None)
    environment.pop("IMAGEIO_FFMPEG_EXE", None)
    command = [binary, "-hide_banner", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe", *args]
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=20,
                            env=environment, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    number = len(records)
    stdout, stderr = evidence / f"native-{number}.stdout.raw", evidence / f"native-{number}.stderr.raw"
    stdout.write_bytes(result.stdout)
    stderr.write_bytes(result.stderr)
    records.append(dict(command=command, exit=result.returncode, stdout=_pin(stdout), stderr=_pin(stderr)))
    assert result.returncode == 0 and not result.stderr, result.stderr[-2000:]
    return result.stdout


@pytest.fixture(scope="module")
def alac_native(tmp_path_factory, request):
    root = tmp_path_factory.mktemp("collection-alac")
    ledger = request.config.getoption("og_evidence_dir", default=None)
    evidence = Path(ledger).parent / "collection-alac" if ledger else root / "evidence"
    evidence.mkdir(exist_ok=False)
    binary = ffmpeg_exe()
    assert hashlib.sha256(Path(binary).read_bytes()).hexdigest() == (
        "2ce797a0f88d7f067180338fb227f7b1928ea727bd9a4d7a1d022f7c52af71a3")
    fixtures, records = {}, []
    # Both contain a non-full final ALAC packet. The 24-bit low byte is not zero.
    for name, rate, bits, channels, samples, faststart in (
            ("pcm24", 48000, 24, 2, 12301, False), ("pcm16", 44100, 16, 1, 4413, True)):
        source, expected = bytearray(), bytearray()
        for index in range(samples):
            for channel in range(channels):
                sample = ((index * 104729 + channel * 315827) % (1 << bits)) - (1 << (bits - 1))
                source.extend(sample.to_bytes(bits // 8, "little", signed=True))
                expected.extend(struct.pack("<i", sample << (32 - bits)))
        if bits == 24:
            assert any(source[::3]), "exercise actual 24-bit values below 16-bit precision"
        wav, path = evidence / (name + ".wav"), evidence / (name + ".m4a")
        with wave.open(str(wav), "wb") as output:
            output.setparams((channels, bits // 8, rate, samples, "NONE", "not compressed"))
            output.writeframes(source)
        _native(binary, ["-n", "-f", "wav", "-i", str(wav), "-map", "0:a:0", "-c:a", "alac",
                         *(["-movflags", "+faststart"] if faststart else []), "-f", "ipod", str(path)],
                evidence, records)
        actual = _native(binary, ["-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0",
                                  "-i", str(path), "-map", "0:a:0", "-c:a", "pcm_s32le", "-f", "s32le", "-"],
                         evidence, records)
        assert actual == expected and len(actual) == samples * channels * 4
        fixtures[name] = dict(path=path, wav=wav, raw=path.read_bytes(), rate=rate, bits=bits,
                              channels=channels, samples=samples, pcm_sha256=hashlib.sha256(expected).hexdigest())
    aac = evidence / "owned-aac.m4a"
    _native(binary, ["-n", "-f", "wav", "-i", str(fixtures["pcm24"]["wav"]), "-map", "0:a:0",
                     "-c:a", "aac", "-b:a", "128k", "-f", "ipod", str(aac)], evidence, records)
    fixtures["aac"] = dict(path=aac, raw=aac.read_bytes())
    manifest = dict(scope="Generated PCM with independent Python s32 values and actual local native decode; "
                          "no public/user recording, account or authorization evidence",
                    ffmpeg=_pin(Path(binary)), records=records,
                    files=[dict(name=name, **{key: value for key, value in fixture.items()
                                               if key not in ("path", "wav", "raw")}, **_pin(fixture["path"]))
                           for name, fixture in fixtures.items()])
    (evidence / "native-fixtures.json").write_text(json.dumps(manifest, indent=2) + "\n", "utf-8")
    return fixtures, binary, evidence


def _descriptor(fixture, **kwargs):
    quality = A.AudioQuality(codec="alac", container="m4a", sample_rate=fixture["rate"],
                             bit_depth=fixture["bits"], channels=fixture["channels"], lossless=True)
    return V.CollectionPayloadDescriptor("music", "m4a", replace(quality, **kwargs), True)


def _box_span(raw, path):
    start, end = 0, len(raw)
    for kind in path:
        offset, matches = start, []
        while offset < end:
            size, found = struct.unpack_from(">I4s", raw, offset)
            assert 8 <= size <= end - offset
            if found == kind:
                matches.append((offset, offset + 8, offset + size))
            offset += size
        assert offset == end and len(matches) == 1, (path, kind, matches)
        box, start, end = matches[0]
    return box, start, end


def _change(raw, path, relative, value):
    result = bytearray(raw)
    _box, start, end = _box_span(raw, path)
    assert relative >= 0 and start + relative + len(value) <= end
    result[start + relative:start + relative + len(value)] = value
    return bytes(result)


TABLE = (b"moov", b"trak", b"mdia", b"minf", b"stbl")


def _false_sample_total(raw):
    # Keep every timing table mutually consistent while changing one final
    # packet's declared sample count. Only a full decode can expose the lie.
    _box, start, _end = _box_span(raw, (*TABLE, b"stts"))
    count = struct.unpack_from(">I", raw, start + 4)[0]
    number, delta = struct.unpack_from(">II", raw, start + 8 + (count - 1) * 8)
    assert number == 1 and 1 < delta < 4096
    raw = _change(raw, (*TABLE, b"stts"), 12 + (count - 1) * 8, struct.pack(">I", delta - 1))
    _box, start, _end = _box_span(raw, (b"moov", b"trak", b"mdia", b"mdhd"))
    assert raw[start] == 0
    samples = struct.unpack_from(">I", raw, start + 16)[0]
    return _change(raw, (b"moov", b"trak", b"mdia", b"mdhd"), 16, struct.pack(">I", samples - 1))


def _bad_frames(raw):
    _box, start, end = _box_span(raw, (b"mdat",))
    return raw[:start] + b"\0" * (end - start) + raw[end:]


def _external_dref(raw):
    # An external-reference flag alone must fail even with an empty location.
    return _change(raw, (b"moov", b"trak", b"mdia", b"minf", b"dinf", b"dref"), 19, b"\0")


@pytest.mark.parametrize("name", ["pcm24", "pcm16"])
def test_real_alac_complete_decode_preserves_known_pcm_precision_and_original_bytes(alac_native, tmp_path, name):
    fixtures, binary, _evidence = alac_native
    fixture = fixtures[name]
    path = tmp_path / "owned.part"
    path.write_bytes(fixture["raw"])
    header = A.inspect_alac_file(path)
    assert header.total_samples == fixture["samples"]
    assert header.total_samples != header.packet_count * header.frame_length
    observed = V.validate_collection_payload(path, _descriptor(fixture), ffmpeg=binary)
    assert (observed.codec, observed.container, observed.sample_rate, observed.bit_depth, observed.channels) == (
        "alac", "m4a", fixture["rate"], fixture["bits"], fixture["channels"])
    assert observed.lossless is observed.verified is True
    assert "完整本地解码" in observed.label and "母带来源未知" in observed.label
    assert path.read_bytes() == fixture["raw"] and list(tmp_path.iterdir()) == [path]


def test_actual_codec_drives_alac_decode_without_a_source_codec_claim(alac_native, tmp_path):
    fixtures, binary, _evidence = alac_native
    path = tmp_path / "owned.part"
    path.write_bytes(fixtures["pcm24"]["raw"])
    value = V.CollectionPayloadDescriptor("music", "m4a", A.AudioQuality(lossless=True), True)
    assert V.validate_collection_payload(path, value, ffmpeg=binary).codec == "alac"


@pytest.mark.parametrize("mismatch", [dict(codec="0"), dict(sample_rate=96000), dict(bit_depth=16), dict(channels=1)])
def test_source_codec_zero_or_wrong_parameters_cannot_override_the_real_file(
        alac_native, tmp_path, monkeypatch, mismatch):
    fixture = alac_native[0]["pcm24"]
    path = tmp_path / "owned.part"
    path.write_bytes(fixture["raw"])
    monkeypatch.setattr(V.subprocess, "Popen", lambda *_a, **_kw: pytest.fail("mismatch must reject before decode"))
    with pytest.raises(UnsupportedError, match="所选来源"):
        V.validate_collection_payload(path, _descriptor(fixture, **mismatch), ffmpeg=alac_native[1])


def test_m4a_container_and_suffix_are_not_evidence_of_alac(alac_native, tmp_path, monkeypatch):
    path = tmp_path / "renamed-alac.m4a"
    path.write_bytes(alac_native[0]["aac"]["raw"])
    assert A.inspect_alac_file(path) is None
    monkeypatch.setattr(V.subprocess, "Popen", lambda *_a, **_kw: pytest.fail("AAC must reject before lossless decode"))
    with pytest.raises(UnsupportedError, match="未能确认无损"):
        V.validate_collection_payload(path, _descriptor(alac_native[0]["pcm24"]), ffmpeg=alac_native[1])


def test_alac_still_requires_full_native_decode_instead_of_header_only_success(alac_native, tmp_path):
    fixture = alac_native[0]["pcm24"]
    path = tmp_path / "owned.part"
    path.write_bytes(fixture["raw"])
    assert A.inspect_audio_file(path).verified
    with pytest.raises(UnsupportedError, match="FFmpeg"):
        V.validate_collection_payload(path, _descriptor(fixture))


@pytest.mark.parametrize("change", [_bad_frames, _false_sample_total])
def test_valid_headers_with_bad_frames_or_coherent_false_sample_totals_fail_real_decode(
        alac_native, tmp_path, change):
    fixture = alac_native[0]["pcm24"]
    path = tmp_path / "owned.part"
    path.write_bytes(change(fixture["raw"]))
    assert A.inspect_audio_file(path).verified and A.inspect_alac_file(path) is not None
    if change is _false_sample_total:
        assert A.inspect_alac_file(path).total_samples == fixture["samples"] - 1
    original = path.read_bytes()
    with pytest.raises(UnsupportedError, match="解码"):
        V.validate_collection_payload(path, _descriptor(fixture), ffmpeg=alac_native[1])
    assert path.read_bytes() == original and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("change", [
    _external_dref,
    lambda raw: _change(raw, (*TABLE, b"stco"), 8, struct.pack(">I", 0)),
    lambda raw: _change(raw, (*TABLE, b"stsd"), 12, b"enca"),
    lambda raw: raw[:-1],
])
def test_external_protected_or_incomplete_layouts_fail_before_native_spawn(alac_native, tmp_path, monkeypatch, change):
    fixture = alac_native[0]["pcm24"]
    path = tmp_path / "owned.part"
    path.write_bytes(change(fixture["raw"]))
    assert A.inspect_alac_file(path) is None
    monkeypatch.setattr(V.subprocess, "Popen", lambda *_a, **_kw: pytest.fail("invalid layout reached decoder"))
    with pytest.raises(UnsupportedError):
        V.validate_collection_payload(path, _descriptor(fixture), ffmpeg=alac_native[1])


def test_alac_command_forces_mov_and_disables_both_reference_options_before_input(alac_native, tmp_path, monkeypatch):
    fixture = alac_native[0]["pcm24"]
    path = tmp_path / "owned.part"
    path.write_bytes(fixture["raw"])
    native, commands, processes = V.subprocess.Popen, [], []

    def observe(command, **kwargs):
        before_input = command[:command.index("-i")]
        assert before_input[before_input.index("-f") + 1] == "mov"
        for option, value in (("-enable_drefs", "0"), ("-use_absolute_path", "0"),
                              ("-protocol_whitelist", "file,pipe"), ("-c:a", "alac"), ("-threads", "1")):
            assert before_input[before_input.index(option) + 1] == value
        assert command[command.index("-i") + 1] == str(path)
        after_input = command[command.index("-i") + 2:]
        assert after_input[after_input.index("-c:a") + 1] == "pcm_s32le"
        assert command[-3:] == ["-f", "framemd5", "-"] and "FFREPORT" not in kwargs["env"]
        commands.append(command)
        process = native(command, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(V.subprocess, "Popen", observe)
    monkeypatch.setenv("FFREPORT", "file=not-a-product-output.log")
    V.validate_collection_payload(path, _descriptor(fixture), ffmpeg=alac_native[1])
    assert len(commands) == len(processes) == 1
    assert processes[0].poll() == 0 and processes[0]._handle.closed
    assert list(tmp_path.iterdir()) == [path]


def test_forced_mov_rejects_a_local_playlist_swapped_after_layout_check(alac_native, tmp_path, monkeypatch):
    fixture = alac_native[0]["pcm24"]
    path = tmp_path / "owned.part"
    path.write_bytes(fixture["raw"])
    original = V._declared_samples

    def swap_owned_file(path, quality, **kwargs):
        samples = original(path, quality, **kwargs)
        path.write_text("ffconcat version 1.0\nfile '" + fixture["wav"].as_posix() + "'\n", "utf-8")
        return samples

    monkeypatch.setattr(V, "_declared_samples", swap_owned_file)
    with pytest.raises(UnsupportedError, match="完整本地解码"):
        V._decode_audio(path, A.inspect_audio_file(path), alac_native[1])
    assert path.read_bytes().startswith(b"ffconcat") and list(tmp_path.iterdir()) == [path]


def test_alac_pcm_budget_rejects_before_decoder_spawn(alac_native, tmp_path, monkeypatch):
    fixture = alac_native[0]["pcm24"]
    path = tmp_path / "owned.part"
    path.write_bytes(fixture["raw"])
    monkeypatch.setattr(V, "MAX_DECODE_PCM_BYTES", fixture["samples"] * fixture["channels"] * 4 - 1)
    monkeypatch.setattr(V.subprocess, "Popen", lambda *_a, **_kw: pytest.fail("PCM budget exceeded before spawn"))
    with pytest.raises(UnsupportedError, match="预算"):
        V.validate_collection_payload(path, _descriptor(fixture), ffmpeg=alac_native[1])


def test_cancel_during_alac_layout_check_keeps_the_existing_transient_type(alac_native, tmp_path, monkeypatch):
    fixture = alac_native[0]["pcm24"]
    path = tmp_path / "owned.part"
    path.write_bytes(fixture["raw"])
    calls = 0

    def cancel():
        nonlocal calls
        calls += 1
        return calls >= 4

    monkeypatch.setattr(V.subprocess, "Popen", lambda *_a, **_kw: pytest.fail("cancelled parser must not spawn"))
    with pytest.raises(TransientError, match="取消"):
        V._decode_audio(path, A.inspect_audio_file(path), alac_native[1], cancel=cancel)
    assert calls == 4 and list(tmp_path.iterdir()) == [path]


def test_cancel_after_real_alac_spawn_reaps_and_closes_the_native_process(alac_native, tmp_path, monkeypatch):
    fixture = alac_native[0]["pcm24"]
    path = tmp_path / "owned.part"
    path.write_bytes(fixture["raw"])
    native, processes, cancelled = V.subprocess.Popen, [], False

    def observe(*args, **kwargs):
        nonlocal cancelled
        process = native(*args, **kwargs)
        processes.append(process)
        cancelled = True
        return process

    monkeypatch.setattr(V.subprocess, "Popen", observe)
    with pytest.raises(TransientError, match="取消"):
        V.validate_collection_payload(path, _descriptor(fixture), ffmpeg=alac_native[1], cancel=lambda: cancelled)
    assert len(processes) == 1 and processes[0].poll() is not None and processes[0]._handle.closed
    assert list(tmp_path.iterdir()) == [path]


def test_alac_uncertain_decoder_cleanup_keeps_ownership_and_takes_priority_over_cancel(
        alac_native, tmp_path, monkeypatch):
    fixture = alac_native[0]["pcm24"]
    path = tmp_path / "owned.part"
    path.write_bytes(fixture["raw"])
    processes, cancelled = [], False
    monkeypatch.setattr(V, "_DECODER_FAULT", threading.Event())
    monkeypatch.setattr(V, "_RETAINED_DECODER_CLEANUPS", [])

    class Handle:
        closed = False

        def Close(self):
            pytest.fail("uncertain native ownership must retain its control handle")

    class UncertainProcess:
        returncode = None
        _handle = Handle()

        def poll(self):
            return None

        def kill(self):
            raise PermissionError("owned fault injection: unconfirmed kill")

        def wait(self, timeout=None):
            assert timeout == 3
            raise subprocess.TimeoutExpired("owned fault injection", timeout)

    def unresolved(*_args, **_kwargs):
        nonlocal cancelled
        process = UncertainProcess()
        processes.append(process)
        cancelled = True
        return process

    monkeypatch.setattr(V.subprocess, "Popen", unresolved)
    with pytest.raises(T.MediaCleanupError) as caught:
        V.validate_collection_payload(path, _descriptor(fixture), ffmpeg=alac_native[1], cancel=lambda: cancelled)
    identity = path.stat()
    assert caught.value.ownership["temporary"] == path
    assert caught.value.ownership["temp_identity"] == (identity.st_dev, identity.st_ino)
    assert caught.value.ownership["process"] is processes[0]
    assert isinstance(caught.value.ownership["operation_error"], TransientError)
    assert caught.value.ownership["control_handle_retained"] and not caught.value.ownership["process_reaped"]
    assert V._DECODER_FAULT.is_set() and V._RETAINED_DECODER_CLEANUPS == [caught.value]
    with pytest.raises(T.MediaCleanupError):
        V.validate_collection_payload(path, _descriptor(fixture), ffmpeg=alac_native[1])
    assert len(processes) == 1 and path.read_bytes() == fixture["raw"]


@pytest.fixture
def alac_server(alac_native, monkeypatch):
    fixture = alac_native[0]["pcm24"]
    media = {"/original.m4a": fixture["raw"], "/aac.m4a": alac_native[0]["aac"]["raw"],
             "/bad-frames.m4a": _bad_frames(fixture["raw"]), "/bad-total.m4a": _false_sample_total(fixture["raw"]),
             "/external.m4a": _external_dref(fixture["raw"])}
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            from urllib.parse import urlsplit

            seen.append((self.path, dict(self.headers)))
            body = media[urlsplit(self.path).path]
            self.send_response(200)
            self.send_header("Content-Type", "audio/mp4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    original = T._run_owned
    monkeypatch.setattr(T, "_run_owned", lambda request, **kwargs: original(request, allow_loopback=True, **kwargs))
    monkeypatch.setattr(base, "DRY_RUN", False)
    try:
        yield f"http://127.0.0.1:{server.server_port}", media, seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()


def _task(origin, path, out, binary):
    item, option = pair(kind="music", format="m4a", url=origin + path,
                        quality=A.AudioQuality(codec="alac", container="m4a", sample_rate=48000,
                                               bit_depth=24, channels=2, lossless=True))
    return create_collection_spec(item, option, str(out), selected=True, lossless_only=True, ffmpeg=binary)


@pytest.mark.parametrize("route", ["/original.m4a", "/aac.m4a", "/bad-frames.m4a", "/bad-total.m4a", "/external.m4a"])
def test_real_owned_transfer_publishes_only_complete_original_alac(alac_native, alac_server, tmp_path, route):
    origin, media, seen = alac_server
    selected = tmp_path / "selected"
    spec = _task(origin, route, selected, alac_native[1])
    output = io.StringIO()
    emitter = Emitter(output)
    if route == "/original.m4a":
        MediaDirectEngine().run(spec, emitter)
        saved = [entry for entry in selected.rglob("*") if entry.is_file()]
        assert len(saved) == 1 and saved[0].suffix == ".m4a" and saved[0].read_bytes() == media[route]
        assert "完整本地解码" in output.getvalue() and emitter.ok == 1
    else:
        with pytest.raises(UnsupportedError):
            MediaDirectEngine().run(spec, emitter)
        assert not [entry for entry in selected.rglob("*") if entry.is_file()] and emitter.ok == 0
    assert seen and not list(selected.rglob("*.ogmedia"))
    for _url, headers in seen:
        assert not {"cookie", "authorization", "proxy-authorization"} & {key.lower() for key in headers}


def test_actual_cli_worker_and_transport_preserve_alac_bytes_and_private_profiles(alac_native, alac_server):
    origin, media, _seen = alac_server
    evidence = alac_native[2] / "cli-alac"
    evidence.mkdir()
    environment = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
                       HTTP_PROXY="", HTTPS_PROXY="", ALL_PROXY="", NO_PROXY="127.0.0.1,localhost",
                       OG_VISITOR="0", OG_XHS_BROWSER="0")
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR"):
        folder = evidence / "isolated" / key
        folder.mkdir(parents=True)
        environment[key] = str(folder)
    environment["HOMEDRIVE"], environment["HOMEPATH"] = os.path.splitdrive(environment["HOME"])
    (evidence / "fixture-origin.json").write_text(json.dumps(dict(origin=origin)), "utf-8")
    spec = _task(origin, "/original.m4a", evidence / "downloads", alac_native[1])
    code = ("import sys\n" + f"sys.path.insert(0,{str(ROOT)!r})\n"
            "from tests.test_v027_media_workflow import _worker_fixture\n"
            "raise SystemExit(_worker_fixture(sys.argv[1]))\n")
    result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code, str(evidence)],
                            input=spec.to_json().encode("utf-8") + b"\n", cwd=evidence, env=environment,
                            capture_output=True, timeout=35, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    (evidence / "stdout.raw").write_bytes(result.stdout)
    (evidence / "stderr.raw").write_bytes(result.stderr)
    events = [event for line in result.stdout.decode("utf-8").splitlines() if (event := parse_line(line))]
    assert result.returncode == 0 and not [event for event in events if event["t"] == "error"], result.stderr[-2000:]
    saved = [entry for entry in (evidence / "downloads").rglob("*") if entry.is_file()]
    assert len(saved) == 1 and saved[0].read_bytes() == media["/original.m4a"]
    workers = [json.loads(path.read_text("utf-8")) for path in evidence.glob("worker-*.json")]
    transports = [json.loads(path.read_text("utf-8")) for path in evidence.glob("transport-*.json")]
    assert len(workers) == 1 and all(row["production_cli"] and row["private_profiles"] and row["no_native_bt"]
                                   and row["forbidden_attempts"] == [] and row["exit"] == 0 for row in workers)
    assert len(transports) == 2 and all(row["production_protocol"] and row["private_profiles"]
                                      and row["forbidden_attempts"] == [] and row["exit"] == 0 for row in transports)
    (evidence / "result.json").write_text(json.dumps(dict(actual_cli=True, saved=_pin(saved[0]),
        workers=workers, transports=transports, scope="owned generated ALAC only"), indent=2) + "\n", "utf-8")
