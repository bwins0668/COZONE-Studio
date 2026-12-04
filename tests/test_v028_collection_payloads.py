"""Real local payload transfer and publication, using only owned media/books."""
from __future__ import annotations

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

from cozone.core import media_transport
from cozone.core.audio_quality import AudioQuality, inspect_audio_file
from cozone.core.collection_admission import create_collection_spec
from cozone.core.errors import UnsupportedError
from cozone.core.events import Emitter, parse_line
from cozone.engines import base
from cozone.engines.media_direct import MediaDirectEngine
from tests.site_server import ffmpeg_exe
from tests.test_v028_collection_admission import pair
from tests.test_v028_ebook_validation import epub_bytes, pdf_bytes

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def media_files(tmp_path):
    wav = tmp_path / "owned-original.wav"
    samples = b"".join(struct.pack("<i", (index * 104729) % 16777216 - 8388608)[:3]
                       for index in range(48000 * 5))
    assert any(samples[index] for index in range(0, len(samples), 3)), "exercise meaningful 24-bit low bytes"
    with wave.open(str(wav), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(3)
        output.setframerate(48000)
        output.writeframes(samples)
    flac = tmp_path / "owned-original.flac"
    process = subprocess.run([ffmpeg_exe(), "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe", "-f", "wav",
                              "-i", str(wav), "-map", "0:a:0", "-c:a", "flac", "-sample_fmt", "s32",
                              "-f", "flac", str(flac)], capture_output=True, timeout=15,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert process.returncode == 0, process.stderr
    observed = inspect_audio_file(flac)
    assert observed.lossless and observed.verified and observed.bit_depth == 24 and observed.sample_rate == 48000
    shorter = tmp_path / "owned-shorter.flac"
    process = subprocess.run([ffmpeg_exe(), "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe", "-f", "wav",
                              "-i", str(wav), "-t", "2", "-map", "0:a:0", "-c:a", "flac", "-sample_fmt", "s32",
                              "-f", "flac", str(shorter)], capture_output=True, timeout=15,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert process.returncode == 0, process.stderr
    short_raw = bytearray(shorter.read_bytes())
    declared = int.from_bytes(short_raw[18:26], "big")
    short_raw[18:26] = ((declared & ~((1 << 36) - 1)) | (48000 * 5)).to_bytes(8, "big")
    return {"/audio.wav": ("audio/wav", wav.read_bytes()), "/audio.flac": ("audio/flac", flac.read_bytes()),
            "/bad.flac": ("audio/flac", flac.read_bytes()[:128]),
            "/short.flac": ("audio/flac", bytes(short_raw)),
            "/book.epub": ("application/zip", epub_bytes()), "/paper.pdf": ("application/pdf", pdf_bytes()),
            "/bad.epub": ("application/epub+zip", epub_bytes(changes={"OEBPS/content.opf": b"<broken>"})),
            "/bad.pdf": ("application/pdf", b"%PDF-1.4\nnot a valid PDF\n%%EOF\n")}


@pytest.fixture
def local_files(media_files, monkeypatch):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            from urllib.parse import urlsplit

            seen.append((self.path, dict(self.headers)))
            mime, raw = media_files[urlsplit(self.path).path]
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    original = media_transport._run_owned

    def fixture_run(request, **kwargs):
        return original(request, allow_loopback=True, **kwargs)

    monkeypatch.setattr(media_transport, "_run_owned", fixture_run)
    monkeypatch.setattr(base, "DRY_RUN", False)
    try:
        yield f"http://127.0.0.1:{server.server_port}", media_files, seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()


def task(origin, path, out, *, declared=None):
    kind = "ebooks" if path.endswith(("epub", "pdf")) else "music"
    format = path.rsplit(".", 1)[-1]
    item, option = pair(kind=kind, format=format, url=origin + path + "?signature=owned-fixture", quality=declared)
    return create_collection_spec(item, option, str(out), selected=True, lossless_only=kind == "music",
                                  ffmpeg=ffmpeg_exe())


@pytest.mark.parametrize("path", ["/audio.flac", "/audio.wav", "/book.epub", "/paper.pdf"])
def test_actual_original_bytes_and_verified_payload_are_published_once(local_files, tmp_path, path):
    origin, media, seen = local_files
    quality = AudioQuality(lossless=True, sample_rate=48000, bit_depth=24, channels=1) if "audio" in path else None
    spec = task(origin, path, tmp_path / "chosen", declared=quality)
    output = io.StringIO()
    emitter = Emitter(output)
    MediaDirectEngine().run(spec, emitter)
    files = [entry for entry in (tmp_path / "chosen").rglob("*") if entry.is_file()]
    assert len(files) == 1 and files[0].read_bytes() == media[path][1]
    assert hashlib.sha256(files[0].read_bytes()).hexdigest() == hashlib.sha256(media[path][1]).hexdigest()
    assert files[0].parent.parts[-2:] == ("music" if "audio" in path else "ebooks", "fixture")
    assert emitter.ok == 1 and emitter.fail == emitter.skip == 0
    assert not list((tmp_path / "chosen").rglob("*.ogmedia"))
    for _url, headers in seen:
        assert not {"cookie", "authorization", "proxy-authorization"} & {name.lower() for name in headers}
    if "audio" in path:
        observed = inspect_audio_file(files[0])
        assert observed.lossless and observed.verified and observed.bit_depth == 24
        assert "文件参数已核验" in output.getvalue()
        assert "完整本地解码" in output.getvalue() and "未完整解码" not in output.getvalue()


@pytest.mark.parametrize("path,quality", [
    ("/bad.flac", AudioQuality(lossless=True, bit_depth=24)),
    ("/short.flac", AudioQuality(lossless=True, bit_depth=24)),
    ("/audio.flac", AudioQuality(lossless=True, bit_depth=16)),
    ("/audio.wav", AudioQuality(lossless=True, sample_rate=96000)),
    ("/bad.epub", None), ("/bad.pdf", None),
])
def test_invalid_or_downgraded_owned_files_are_never_published(local_files, tmp_path, path, quality):
    origin, _media, _seen = local_files
    spec = task(origin, path, tmp_path / "rejected", declared=quality)
    with pytest.raises(UnsupportedError):
        MediaDirectEngine().run(spec, Emitter(io.StringIO()))
    assert not [entry for entry in (tmp_path / "rejected").rglob("*") if entry.is_file()]


def test_signature_rotation_skips_existing_stable_path_without_network(local_files, tmp_path, monkeypatch):
    origin, _media, seen = local_files
    quality = AudioQuality(lossless=True, bit_depth=24)
    first = task(origin, "/audio.flac", tmp_path / "chosen", declared=quality)
    MediaDirectEngine().run(first, Emitter(io.StringIO()))
    before = len(seen)
    item, option = pair(url=origin + "/audio.flac?signature=rotated", quality=quality)
    second = create_collection_spec(item, option, str(tmp_path / "chosen"), selected=True,
                                    lossless_only=True, ffmpeg=ffmpeg_exe())
    monkeypatch.setattr(media_transport, "probe_media", lambda *_a, **_k: pytest.fail("stable existing work probed"))
    emitter = Emitter(io.StringIO())
    MediaDirectEngine().run(second, emitter)
    assert emitter.skip == 1 and len(seen) == before


def test_lossless_verification_respects_space_reserve_for_bounded_decode_metadata(local_files, tmp_path, monkeypatch):
    from cozone.core.errors import DiskFullError
    from cozone.engines import media_direct

    origin, _media, _seen = local_files
    spec = task(origin, "/audio.flac", tmp_path / "reserve", declared=AudioQuality(lossless=True, bit_depth=24))
    spec.options.min_free_mb = 16
    monkeypatch.setattr(media_direct, "free_space", lambda _path: (20 * 1024**2, 1024**3))
    with pytest.raises(DiskFullError):
        MediaDirectEngine().run(spec, Emitter(io.StringIO()))
    assert not [entry for entry in (tmp_path / "reserve").rglob("*") if entry.is_file()]


@pytest.mark.parametrize("path", ["/audio.flac", "/book.epub"])
def test_actual_cli_worker_and_nested_transport_keep_private_profiles(local_files, tmp_path, request, path):
    origin, media, _seen = local_files
    parent = request.config.getoption("og_evidence_dir", default=None)
    root = Path(parent).parent / "collection-pipeline" if parent is not None else tmp_path / "retained"
    evidence = root / ("cli-" + path.rsplit(".", 1)[-1])
    evidence.mkdir(parents=True)
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
               HTTP_PROXY="", HTTPS_PROXY="", ALL_PROXY="", NO_PROXY="127.0.0.1,localhost",
               OG_VISITOR="0", OG_XHS_BROWSER="0")
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR"):
        folder = evidence / "isolated" / key
        folder.mkdir(parents=True)
        env[key] = str(folder)
    env["HOMEDRIVE"], env["HOMEPATH"] = os.path.splitdrive(env["HOME"])
    (evidence / "fixture-origin.json").write_text(json.dumps({"origin": origin}), "utf-8")
    spec = task(origin, path, evidence / "downloads",
                declared=AudioQuality(lossless=True, bit_depth=24) if "audio" in path else None)
    code = ("import sys\n" + f"sys.path.insert(0,{str(ROOT)!r})\n"
            "from tests.test_v027_media_workflow import _worker_fixture\n"
            "raise SystemExit(_worker_fixture(sys.argv[1]))\n")
    process = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code, str(evidence)],
                             input=spec.to_json().encode("utf-8") + b"\n", cwd=evidence, env=env,
                             capture_output=True, timeout=35, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    (evidence / "stdout.log").write_bytes(process.stdout)
    (evidence / "stderr.log").write_bytes(process.stderr)
    (evidence / "test-source.py").write_bytes(Path(__file__).read_bytes())
    rows = [event for line in process.stdout.decode("utf-8").splitlines() if (event := parse_line(line))]
    assert process.returncode == 0 and not [row for row in rows if row["t"] == "error"], process.stderr[-5000:]
    saved = [entry for entry in (evidence / "downloads").rglob("*") if entry.is_file()]
    assert len(saved) == 1 and saved[0].read_bytes() == media[path][1]
    workers = [json.loads(entry.read_text("utf-8")) for entry in evidence.glob("worker-*.json")]
    assert len(workers) == 1 and all(row["production_cli"] and row["private_profiles"] and row["no_native_bt"]
                                   and row["forbidden_attempts"] == [] and row["exit"] == 0 for row in workers)
    transports = [json.loads(entry.read_text("utf-8")) for entry in evidence.glob("transport-*.json")]
    assert len(transports) == 2 and all(row["production_protocol"] and row["private_profiles"]
                                      and row["forbidden_attempts"] == [] and row["exit"] == 0 for row in transports)
    manifest = dict(scenario=path, production_cli=True, private_profiles=True, no_native_bt=True,
                    bytes=len(media[path][1]), sha256=hashlib.sha256(media[path][1]).hexdigest(),
                    saved=str(saved[0]), workers=workers, transports=transports, stderr_bytes=len(process.stderr))
    (evidence / "result.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", "utf-8")
