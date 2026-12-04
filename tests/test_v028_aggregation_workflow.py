"""Actual aggregation UI, providers, one-shot approval and ordinary CLI downloads.

All network data comes from one owned HTTP fixture. Only the private transport
test lease and source worker launcher are injected; provider parsing, controller,
page approval, Scheduler, production CLI and payload validation remain real.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import wave
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from og_workflow_python import require_workflow_python, workflow_python  # noqa: E402  (portable interpreter choice)

ROOT = Path(__file__).resolve().parents[1]
BASE = Path(tempfile.gettempdir()) / "og"
PYTHON = workflow_python()
PROFILE_KEYS = ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR")
SCENARIOS = ("music24", "lossy_rejected", "ebooks", "source_import", "zlib_auth")


def _save(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", "utf-8")


def _pin(path):
    path = Path(path)
    raw = path.read_bytes()
    return dict(path=str(path), bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())


@pytest.mark.skip(reason="v0.30 简化页面已移除来源选择、手动解析和确认框；此流程测试针对旧界面")
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_actual_main_window_aggregation_selection_and_transfer(scenario, request):
    # This exact historical scope marker is the production transport's private
    # fixture protocol, not a public app option or an environment permission.
    global PYTHON
    PYTHON = require_workflow_python(("PySide6", "imageio_ffmpeg"), suite="v0.28 aggregation workflow")
    BASE.mkdir(parents=True, exist_ok=True)
    evidence = BASE / ("og-v027-selfcheck-" + secrets.token_hex(16))
    evidence.mkdir()
    (evidence / ".cozone-resource-selfcheck").write_text("cozone-resource-selfcheck-v2", "utf-8")
    env = {key: value for key, value in os.environ.items()
           if key.upper() not in {"FFREPORT", "IMAGEIO_FFMPEG_EXE"}}
    env.update(QT_QPA_PLATFORM="offscreen", PYTHONFAULTHANDLER="1", PYTHONNOUSERSITE="1",
               PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", HTTP_PROXY="", HTTPS_PROXY="",
               ALL_PROXY="", NO_PROXY="127.0.0.1,localhost", OG_VISITOR="0", OG_XHS_BROWSER="0",
               OG_TEST_PYTHON=str(PYTHON))
    for key in PROFILE_KEYS:
        directory = evidence / key
        directory.mkdir()
        env[key] = str(directory)
    env["HOMEDRIVE"], env["HOMEPATH"] = os.path.splitdrive(env["HOME"])
    (evidence / "test-source.py").write_bytes(Path(__file__).read_bytes())
    argv = [str(PYTHON), "-I", "-B", "-X", "utf8", "-X", "faulthandler",
            str(Path(__file__).resolve()), "--aggregation-gui-fixture", str(evidence), scenario]
    with (evidence / "stdout.log").open("xb") as stdout, (evidence / "stderr.log").open("xb") as stderr:
        process = subprocess.run(argv, cwd=evidence, env=env, stdout=stdout, stderr=stderr, timeout=60)
    _save(evidence / "child-exit.json", dict(returncode=process.returncode, command=argv, budget_seconds=60))
    result_path = evidence / "result.json"
    result = json.loads(result_path.read_text("utf-8")) if result_path.is_file() else {}
    parent = request.config.getoption("og_evidence_dir", default=None)
    missing_metadata = []
    if parent is not None:
        folder = Path(parent).parent / "aggregation-workflow"
        folder.mkdir(exist_ok=True)
        retained = folder / scenario
        retained.mkdir()
        names = ("result.json", "child-exit.json", "child-info.json", "child-phases.jsonl", "stdout.log",
                 "stderr.log", "test-source.py", "output-byte-manifest.json", "fixture-origin.json",
                 "fixture-byte-manifest.json")
        missing_metadata = [name for name in names if not (evidence / name).is_file()]
        paths = [evidence / name for name in names if (evidence / name).is_file()]
        paths += sorted(evidence.glob("worker-*.json")) + sorted(evidence.glob("transport-*.json"))
        paths += sorted(evidence.glob("ffmpeg-*.json")) + sorted(evidence.glob("ffmpeg-*.log"))
        pins = {}
        for path in paths:
            target = retained / path.name
            raw = path.read_bytes()
            with target.open("xb") as stream:
                stream.write(raw)
            assert target.read_bytes() == raw
            pins[path.name] = _pin(target)
        _save(folder / (scenario + ".json"), dict(nodeid=request.node.nodeid,
              original_child_budget_seconds=60, observed=result, missing_metadata=missing_metadata, metadata=pins))
    assert process.returncode == 0 and result.get("ok"), (
        str(evidence) + "\n" + (evidence / "stderr.log").read_text("utf-8", errors="replace")[-6000:]
        + "\n" + json.dumps(result, ensure_ascii=False))
    assert result["scenario"] == scenario and result["automatic_gc_enabled"]
    assert result["no_native_bt"] and result["no_auto_admission"] and result["event_loop_exit"] == 0
    assert result["qt_errors"] == [] and result["forbidden_attempts"] == []
    assert result["all_observed_processes_exited"] and result["controller_physical_active_final"] == 0
    assert not missing_metadata
    if scenario == "music24":
        assert result["music"]["verified_lossless"] and result["music"]["source_bytes_preserved"]
        assert result["music"]["native_low_bits_nonzero"] and result["music"]["decoded_pcm_matches"]
        assert len(result["saved_files"]) == 1 and result["actual_file_events"] == 1
    elif scenario == "lossy_rejected":
        assert result["music"]["no_lossy_fallback"] and result["music"]["failed_without_publishing"]
        assert result["actual_file_events"] == 0 and result["saved_files"] == []
    elif scenario == "ebooks":
        assert result["ebooks"]["validated_epub_pdf"] and result["ebooks"]["source_bytes_preserved"]
        assert len(result["saved_files"]) == 2 and result["actual_file_events"] == 2
    elif scenario == "source_import":
        assert all(result["source_import"].values())
        assert result["actual_file_events"] == 0 and result["saved_files"] == []
    else:
        assert result["ebooks"]["no_auth_download"] and result["ebooks"]["login_is_not_payload"]
        assert result["actual_file_events"] == 0 and result["saved_files"] == []

def _private_profiles(evidence):
    for key in PROFILE_KEYS:
        assert Path(os.environ[key]).resolve() == evidence / key
    assert not any(key.upper() in {"FFREPORT", "IMAGEIO_FFMPEG_EXE"} for key in os.environ)


def _install_guards(attempts):
    import importlib.abc

    blocked = ("libtorrent", "cozone.engines.bt_engine", "cozone.engines.bt_session",
               "cozone.core.resource_bt")

    class Tripwire(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if any(fullname == item or fullname.startswith(item + ".") for item in blocked):
                attempts.append(fullname)
                raise AssertionError("Native BT import: " + fullname)
            return None

    sys.meta_path.insert(0, Tripwire())

    def audit(event, args):
        if event == "socket.connect" and args[1][0] not in ("127.0.0.1", "::1"):
            attempts.append("connect:" + str(args[1][0]))
            raise AssertionError("Non-loopback connection")
        if event == "socket.getaddrinfo" and str(args[0]) not in ("127.0.0.1", "localhost", "::1"):
            attempts.append("dns:" + str(args[0]))
            raise AssertionError("Non-loopback DNS")

    sys.addaudithook(audit)


def _allow_fixture_transport(observations, evidence):
    from urllib.parse import urlsplit
    from cozone.core import media_transport as transport

    original = transport._run_owned

    def run(request, **kwargs):
        expected = json.loads((evidence / "fixture-origin.json").read_text("utf-8"))["origin"]
        parsed, allowed = urlsplit(request["url"]), urlsplit(expected)
        assert (parsed.scheme, parsed.netloc) == (allowed.scheme, allowed.netloc), "outside owned fixture origin"
        kwargs["allow_loopback"] = True
        row = dict(operation=request["operation"], path=parsed.path, completed=False,
                   private_scope_origin=expected)
        observations.append(row)
        try:
            with transport._fixture_loopback_scope(evidence, only_origins=(expected,)):
                result = original(request, **kwargs)
        except BaseException as error:
            row.update(error_type=type(error).__name__, error=str(error))
            raise
        row["completed"] = True
        return result

    transport._run_owned = run
    transport._worker_command = lambda: [str(PYTHON), "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
                                         "--aggregation-transport-fixture", str(evidence)]


def _transport_fixture(evidence):
    evidence = Path(evidence).resolve()
    _private_profiles(evidence)
    sys.path.insert(0, str(ROOT))
    forbidden = []
    _install_guards(forbidden)
    from cozone.core import media_transport as transport

    result = transport.worker_main()
    assert not forbidden
    _save(evidence / ("transport-" + str(os.getpid()) + ".json"),
          dict(pid=os.getpid(), production_protocol=True, private_profiles=True,
               no_native_bt=True, forbidden_attempts=forbidden, exit=result))
    return result


def _worker_fixture(evidence):
    evidence = Path(evidence).resolve()
    _private_profiles(evidence)
    sys.path.insert(0, str(ROOT))
    observations, forbidden = [], []
    _install_guards(forbidden)
    _allow_fixture_transport(observations, evidence)
    from cozone.__main__ import main

    sys.argv[:] = [sys.argv[0], "--worker"]
    result = main()
    from cozone.core.settings import app_dir

    assert app_dir().resolve().is_relative_to(evidence) and not forbidden
    _save(evidence / ("worker-" + str(os.getpid()) + ".json"),
          dict(pid=os.getpid(), production_cli=True, private_profiles=True, no_native_bt=True,
               forbidden_attempts=forbidden, exit=result, transports=observations))
    return result


def _owned_ffmpeg(exe, arguments, evidence, records):
    from cozone.core.resource_browser import _OwnedJob
    from cozone.core.resource_parse import _resume

    number = len(records)
    output, error = evidence / f"ffmpeg-{number:02d}.stdout.log", evidence / f"ffmpeg-{number:02d}.stderr.log"
    argv = [exe, "-hide_banner", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe", *arguments]
    job, process = _OwnedJob(), None
    row = dict(argv=argv, cwd=str(evidence), timeout_seconds=20, assigned_before_resume=False)
    started = time.monotonic()
    try:
        with output.open("xb") as stdout, error.open("xb") as stderr:
            process = subprocess.Popen(argv, cwd=evidence, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                       creationflags=subprocess.CREATE_NO_WINDOW | 0x4)
            row["pid"] = process.pid
            job.assign(process)
            row["assigned_before_resume"] = True
            _resume(process)
            row["exit"] = process.wait(timeout=20)
    finally:
        try:
            job.drain()
            row["active_processes_final"] = job.active()
            assert row["active_processes_final"] == 0
        finally:
            try:
                job.close()
                row["job_handle_closed"] = True
            finally:
                if process is not None:
                    try:
                        if process.poll() is None:
                            process.kill()
                        process.wait(timeout=5)
                        row["process_reaped"] = True
                    finally:
                        process._handle.Close()
                        row["process_handle_closed"] = True
                row["seconds"] = time.monotonic() - started
                records.append(row)
                _save(evidence / f"ffmpeg-{number:02d}.json", row)
    assert output.stat().st_size <= 65536 and error.stat().st_size <= 65536
    assert row["exit"] == 0, error.read_text("utf-8", errors="replace")[-2000:]
    return output.read_text("ascii").strip()


def _make_audio(evidence, records, *, make_mp3=False):
    from importlib.resources import files

    binary_root = Path(str(files("imageio_ffmpeg").joinpath("binaries"))).resolve()
    exe = (binary_root / "ffmpeg-win-x86_64-v7.1.exe").resolve()
    assert exe.is_file() and exe.parent == binary_root
    frames, rate, channels = 96000 * 5, 96000, 2
    raw, expected = bytearray(), hashlib.sha256()
    nonzero_low_bits = False
    for frame in range(frames):
        for channel in range(channels):
            sample = (frame * 69493 + channel * 3719) % (1 << 24) - (1 << 23)
            raw.extend(sample.to_bytes(3, "little", signed=True))
            shifted = sample << 8
            nonzero_low_bits |= bool((shifted >> 8) & 0xff)
            expected.update(struct.pack("<i", shifted))
    assert nonzero_low_bits
    fixtures = evidence / "fixtures"
    fixtures.mkdir(exist_ok=True)
    source, flac = fixtures / "owned-24.wav", fixtures / "owned-24.flac"
    with wave.open(str(source), "wb") as stream:
        stream.setnchannels(channels)
        stream.setsampwidth(3)
        stream.setframerate(rate)
        stream.writeframes(raw)
    _owned_ffmpeg(str(exe), ["-n", "-i", str(source), "-map", "0:a:0", "-c:a", "flac", "-f", "flac", str(flac)],
                  evidence, records)
    expected_hash = "SHA256=" + expected.hexdigest()
    decoded = _owned_ffmpeg(str(exe), ["-i", str(flac), "-map", "0:a:0", "-c:a", "pcm_s32le", "-f", "hash",
                                      "-hash", "sha256", "pipe:1"], evidence, records)
    assert decoded == expected_hash
    result = dict(executable=str(exe), executable_pin=_pin(exe), flac=flac,
                  expected_pcm_hash=expected_hash, sample_rate=rate,
                  bit_depth=24, channels=channels, frames=frames, samples=frames * channels,
                  native_low_bits_nonzero=nonzero_low_bits)
    if make_mp3:
        mp3 = fixtures / "owned-lossy.mp3"
        _owned_ffmpeg(str(exe), ["-n", "-i", str(source), "-map", "0:a:0", "-c:a", "libmp3lame", "-b:a", "128k",
                                "-f", "mp3", str(mp3)], evidence, records)
        result["mp3"] = mp3
    return result


def _make_epub():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        archive.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" '
                         'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile '
                         'full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
                         '</rootfiles></container>')
        archive.writestr("OEBPS/content.opf", '<?xml version="1.0"?><package version="3.0" unique-identifier="book" '
                         'xmlns="http://www.idpf.org/2007/opf"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                         '<dc:identifier id="book">urn:uuid:owned-aggregation-fixture</dc:identifier>'
                         '<dc:title>Owned fixture book</dc:title><dc:language>en</dc:language>'
                         '<meta property="dcterms:modified">2026-11-15T00:00:00Z</meta></metadata><manifest>'
                         '<item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>'
                         '<item id="nav" href="nav.xhtml" properties="nav" media-type="application/xhtml+xml"/>'
                         '</manifest><spine><itemref idref="chapter"/></spine></package>')
        archive.writestr("OEBPS/chapter.xhtml", '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
                         '<title>Owned test</title></head><body><p>Original generated fixture text.</p></body></html>')
        archive.writestr("OEBPS/nav.xhtml", '<html xmlns="http://www.w3.org/1999/xhtml" '
                         'xmlns:epub="http://www.idpf.org/2007/ops"><head><title>Contents</title></head><body>'
                         '<nav epub:type="toc"><ol><li><a href="chapter.xhtml">Owned test</a></li></ol>'
                         '</nav></body></html>')
    return output.getvalue()


def _make_pdf():
    raw = bytearray(b"%PDF-1.7\n% Owned aggregation fixture\n")
    objects = (b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Contents 4 0 R >>",
               b"<< /Length 0 >>\nstream\n\nendstream")
    offsets = [0]
    for number, body in enumerate(objects, 1):
        offsets.append(len(raw))
        raw.extend(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = len(raw)
    raw.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        raw.extend(f"{offset:010d} 00000 n \n".encode())
    raw.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(raw)


def _source_entry(origin, kind):
    return dict(id="workflow_" + kind, name="Owned fixture " + kind, kind=kind, provider="json", enabled=True,
                config=dict(search_url=origin + "/" + kind + "/search?q={query}",
                            detail_url=origin + "/" + kind + "/detail/{id}"))


def _quality(bits=24):
    return dict(codec="flac", container="flac", sample_rate=96000, bit_depth=bits, channels=2,
                lossless=True, label="Fixture source declaration; verify the file")


def _option(origin, item_id, option_id, path, *, format="flac", mime="audio/flac", quality=None):
    value = dict(id=option_id, title="Owned " + option_id, url=origin + path, format=format, mime=mime,
                 availability="public", source_url=origin + "/record/" + item_id,
                 license="Original generated test fixture", recording_id=item_id)
    if quality is not None:
        value["quality"] = quality
    return value


def _responses(origin, payloads):
    def json_body(value):
        return "application/json", json.dumps(value).encode()

    book_items = {"epub": ("Owned EPUB book", "epub"), "pdf": ("Owned PDF book", "pdf")}
    result = {
        "/source-config": json_body(dict(schema="omnigrab.aggregation-sources.v1",
                                         sources=[_source_entry(origin, "music")])),
        "/source-qing": ("application/json", b'/** Owned declaration-only fixture */\n'
                         b'{"lines":[{"id":"kw","name":"Owned declaration","searchApi":"searchKw",'
                         b'"detailApi":"getMusicUrl","levels":["lossless","hires"]}]}'),
        "/music/detail/music24": json_body(dict(options=[
            _option(origin, "music24", "flac16", "/unused-16.flac", quality=_quality(16)),
            _option(origin, "music24", "flac24", "/owned-24.flac", quality=_quality())])),
        "/music/detail/bad": json_body(dict(options=[
            _option(origin, "bad", "bad_flac24", "/bad.flac", quality=_quality()),
            _option(origin, "bad", "fallback_mp3", "/fallback.mp3", format="mp3", mime="audio/mpeg",
                    quality=dict(codec="mp3", container="mp3", bitrate=128000, lossless=False))])),
        "/s": ("text/html; charset=utf-8", b'<div id="searchResultBox"><div class="resItemBoxBooks">'
               b'<table class="resItemTable"><tr class="bookRow"><td><h3>'
               b'<a href="/book/owned-fixture-book">Owned fixture book</a></h3>'
               b'<div class="authors">Fixture author</div><div class="bookProperty">'
               b'<div class="property_label">Language:</div><div class="property_value">English</div>'
               b'</div></td></tr></table></div></div>'),
        "/book/owned-fixture-book": ("text/html; charset=utf-8", b'<h1 itemprop="name">Owned fixture book</h1>'
               b'<div class="bookProperty"><div class="property_label">Extension:</div>'
               b'<div class="property_value">EPUB</div></div><a class="btn btn-primary dlButton '
               b'addDownloadedBook" href="/login">Login to Z-lib</a>'),
    }
    for item_id, (_title, extension) in book_items.items():
        result["/ebooks/detail/" + item_id] = json_body(dict(options=[
            _option(origin, item_id, extension, "/owned-book." + extension, format=extension,
                    mime="application/epub+zip" if extension == "epub" else "application/pdf")]))
    result.update(payloads)
    return result


def _gui_fixture(evidence, scenario):
    evidence = Path(evidence).resolve()
    _private_profiles(evidence)
    phases = evidence / "child-phases.jsonl"

    def phase(name):
        _save(evidence / "child-info.json", dict(pid=os.getpid(), phase=name, scenario=scenario))
        with phases.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(pid=os.getpid(), phase=name, scenario=scenario)) + "\n")

    phase("before-imports")
    sys.path.insert(0, str(ROOT))
    import gc
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    from urllib.parse import parse_qs, urlsplit

    forbidden, qt_errors, popens, events, transports, requests, confirms, ffmpeg = [], [], [], [], [], [], [], []
    _install_guards(forbidden)
    original_popen = subprocess.Popen

    def observe_popen(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        popens.append(process)
        return process

    subprocess.Popen = observe_popen
    sys.excepthook = lambda kind, value, tb: qt_errors.append("".join(traceback.format_exception(kind, value, tb)))
    _allow_fixture_transport(transports, evidence)
    from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from cozone import __version__
    from cozone.core import scheduler as scheduler_module
    from cozone.core.aggregation_sources import SourceRegistry, SourceStore
    from cozone.core.settings import Settings, app_dir
    from cozone.gui import theme
    from cozone.gui.main_window import MainWindow

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    theme.bootstrap(app, "light")

    def pump():
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def until(condition, timeout=12):
        deadline = time.monotonic() + timeout
        while not condition():
            pump()
            assert time.monotonic() < deadline, "phase timeout; " + json.dumps(events[-4:], ensure_ascii=False)
            time.sleep(.005)
        pump()

    original_events = scheduler_module.iter_events

    def observe_events(process):
        for event in original_events(process):
            events.append(event)
            yield event

    scheduler_module.iter_events = observe_events
    scheduler_module.worker_command = lambda: ([str(PYTHON), "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
                                              "--aggregation-worker-fixture", str(evidence)], str(ROOT))
    audio = None
    payloads = {}
    if scenario in ("music24", "lossy_rejected"):
        audio = _make_audio(evidence, ffmpeg, make_mp3=scenario == "lossy_rejected")
        payloads["/owned-24.flac"] = ("audio/flac", audio["flac"].read_bytes())
        if scenario == "lossy_rejected":
            payloads["/bad.flac"] = ("audio/flac", audio["mp3"].read_bytes())
            payloads["/fallback.mp3"] = ("audio/mpeg", audio["mp3"].read_bytes())
    if scenario == "ebooks":
        payloads["/owned-book.epub"] = ("application/epub+zip", _make_epub())
        payloads["/owned-book.pdf"] = ("application/pdf", _make_pdf())
    _save(evidence / "fixture-byte-manifest.json", [dict(path=path, content_type=mime, bytes=len(body),
           sha256=hashlib.sha256(body).hexdigest()) for path, (mime, body) in payloads.items()])
    responses = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            parts = urlsplit(self.path)
            requests.append(dict(path=parts.path, query=parts.query))
            if parts.path.endswith("/search"):
                kind = parts.path.strip("/").split("/")[0]
                query = parse_qs(parts.query).get("q", [""])[0].lower()
                item_id = "bad" if "bad" in query else "music24"
                if kind == "ebooks":
                    item_id = "pdf" if "pdf" in query else "epub"
                title = {"music24": "Owned 24-bit track", "bad": "Owned bad source declaration",
                         "epub": "Owned EPUB book", "pdf": "Owned PDF book"}[item_id]
                body = json.dumps(dict(items=[dict(id=item_id, title=title, artists=["Fixture creator"],
                    language="en", source_url=origin + "/record/" + item_id,
                    license="Original generated test fixture")])).encode()
                mime, status = "application/json", 200
            elif parts.path in responses:
                mime, body = responses[parts.path]
                status = 200
            else:
                mime, body, status = "text/plain", b"No fixture payload at this path", 404
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    serving = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
    serving.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    responses.update(_responses(origin, payloads))
    _save(evidence / "fixture-origin.json", dict(origin=origin))
    settings = Settings.load()
    settings.out_dir = str(evidence / "downloads")
    settings.restore_tasks = settings.check_updates = settings.auto_update_kernel = False
    settings.watch_clipboard = settings.health_probe = settings.minimize_to_tray = False
    settings.health_probe_scope, settings.onboarding_state = "off", "done"
    settings.last_seen_version = __version__
    settings.min_free_gb, settings.max_tasks = 0, 1
    settings.limits["sites"] = 1
    settings.audios = settings.documents = True
    store = SourceStore(app_dir())
    if scenario != "source_import":
        entries = [dict(row, enabled=scenario == "zlib_auth" and row["id"] == "zlibrary") for row in store.load()]
        if scenario != "zlib_auth":
            entries.append(_source_entry(origin, "ebooks" if scenario == "ebooks" else "music"))
        store.save(entries)
    if scenario == "zlib_auth":
        from dataclasses import replace
        from cozone.core import aggregation_sources
        from cozone.core.aggregation_http import fetch_document

        def mapped_zlib_fetch(url, **kwargs):
            parts = urlsplit(url)
            assert parts.scheme == "https" and parts.netloc == "z-lib.id"
            assert parts.path == "/s" or parts.path.startswith("/book/")
            mapped = origin + parts.path + (("?" + parts.query) if parts.query else "")
            response = fetch_document(mapped, **kwargs)
            return replace(response, url=url)

        def fixture_registry(kind, **kwargs):
            assert "fetch" not in kwargs
            return SourceRegistry(kind, fetch=mapped_zlib_fetch, **kwargs)

        aggregation_sources.SourceRegistry = fixture_registry
    window = None
    controllers = []
    result = dict(ok=False, scenario=scenario, version=__version__, saved_files=[],
                  no_auto_admission=False, scope="source_actual_gui_and_workers_owned_http_only",
                  music={}, ebooks={}, source_import={}, mapped_zlib_fixture_metadata=scenario == "zlib_auth",
                  public_network_or_TLS_verified=False)
    try:
        assert app_dir().resolve().is_relative_to(evidence)
        window = MainWindow(settings)
        window.show()
        window._set_paused(False)
        pump()
        assert not window.sched.tasks and not requests and not events
        kind = "ebooks" if scenario in ("ebooks", "zlib_auth") else "music"
        window.set_workspace(kind)
        pump()
        page = window.ebook_workspace if kind == "ebooks" else window.music_workspace
        controllers.append(page.controller)
        assert not requests and not window.sched.tasks and not events
        assert type(page.controller).__name__ == "AggregationController"
        result.update(via_mainwindow=True, actual_controller=True, no_auto_admission=True)

        def confirm(confirmed_kind, prepared_specs):
            confirms.append(dict(kind=confirmed_kind, count=len(prepared_specs),
                                 options=[dict(spec.options.media["collection"]) for spec in prepared_specs]))
            return True

        window._ask_collection_downloads = confirm

        def choose_provider(provider_id):
            index = page.provider_combo.findData(provider_id)
            assert index >= 0, "configured provider absent from the actual source selector"
            page.provider_combo.setCurrentIndex(index)
            pump()

        def music_search(query):
            before = len(window.sched.tasks)
            page.query_edit.setText(query)
            QTest.mouseClick(page.search_button, Qt.LeftButton)
            until(lambda: page.controller.physical_active_count == 0 and page.items_model.rowCount() > 0)
            assert len(window.sched.tasks) == before
            assert page.items_model.setData(page.items_model.index(0, 0), Qt.Checked, Qt.CheckStateRole)
            QTest.mouseClick(page.resolve_button, Qt.LeftButton)
            until(lambda: page.controller.physical_active_count == 0 and page.options_model.rowCount() > 0)
            assert len(window.sched.tasks) == before and page.download_button.isEnabled()
            phase("real-music-search-and-details-complete")

        def ebook_search(query):
            before = len(window.sched.tasks)
            page.search_box.setText(query)
            QTest.mouseClick(page.search_button, Qt.LeftButton)
            until(lambda: page.controller.physical_active_count == 0 and page.results_table.rowCount() > 0)
            page.results_table.selectRow(0)
            QTest.mouseClick(page.details_button, Qt.LeftButton)
            until(lambda: page.controller.physical_active_count == 0 and page.options_table.rowCount() > 0)
            page.options_table.selectRow(0)
            pump()
            assert len(window.sched.tasks) == before
            phase("real-ebook-search-and-details-complete")

        def wait_tasks(count, *, failed=False):
            assert len(window.sched.tasks) == count
            until(lambda: all(state.status in (scheduler_module.DONE, scheduler_module.FAILED)
                              for state in window.sched.tasks.values()), timeout=25)
            assert all(state.status == (scheduler_module.FAILED if failed else scheduler_module.DONE)
                       for state in window.sched.tasks.values()), [
                           (state.status, state.message) for state in window.sched.tasks.values()]
            until(lambda: len(list(evidence.glob("worker-*.json"))) == count)

        if scenario in ("music24", "lossy_rejected"):
            choose_provider("workflow_music")
            music_search("Bad source" if scenario == "lossy_rejected" else "Owned track")
            assert not window.sched.tasks and not confirms
            QTest.mouseClick(page.download_button, Qt.LeftButton)
            pump()
            assert confirms and confirms[0]["kind"] == "music" and confirms[0]["count"] == 1
            wait_tasks(1, failed=scenario == "lossy_rejected")
            result["music"].update(search=True, detail=True, explicit_confirmation=True,
                                   actual_worker_transfer=True)
            files = [path for path in (evidence / "downloads" / "music").rglob("*") if path.is_file()]
            if scenario == "music24":
                from cozone.core.audio_quality import inspect_audio_file

                assert len(files) == 1 and files[0].read_bytes() == payloads["/owned-24.flac"][1]
                quality = inspect_audio_file(files[0])
                assert quality.lossless is True and quality.verified is True
                parameters = quality.codec, quality.sample_rate, quality.bit_depth, quality.channels
                assert parameters == ("flac", 96000, 24, 2)
                decoded = _owned_ffmpeg(audio["executable"], ["-i", str(files[0]), "-map", "0:a:0", "-c:a", "pcm_s32le",
                                        "-f", "hash", "-hash", "sha256", "pipe:1"], evidence, ffmpeg)
                assert decoded == audio["expected_pcm_hash"]
                assert not any(row["path"] in ("/unused-16.flac", "/fallback.mp3") for row in requests)
                result["music"].update(verified_lossless=True, source_bytes_preserved=True,
                    decoded_pcm_matches=True, native_low_bits_nonzero=audio["native_low_bits_nonzero"],
                    expected_pcm_hash=audio["expected_pcm_hash"], decoded_pcm_hash=decoded,
                    expected_samples=audio["samples"], quality=quality.to_dict(),
                    trusted_ffmpeg=audio["executable_pin"])
            else:
                assert files == [] and not any(row["path"] == "/fallback.mp3" for row in requests)
                assert any(event.get("t") == "error" for event in events)
                assert any(row["path"] == "/bad.flac" for row in requests)
                result["music"].update(no_lossy_fallback=True, failed_without_publishing=True)
        elif scenario == "ebooks":
            choose_provider("workflow_ebooks")
            for count, query in enumerate(("Owned EPUB", "Owned PDF"), 1):
                ebook_search(query)
                assert page.download_button.isEnabled()
                QTest.mouseClick(page.download_button, Qt.LeftButton)
                pump()
                wait_tasks(count)
            files = [path for path in (evidence / "downloads" / "ebooks").rglob("*") if path.is_file()]
            assert len(files) == 2
            assert {hashlib.sha256(path.read_bytes()).hexdigest() for path in files} == {
                hashlib.sha256(payloads[name][1]).hexdigest() for name in ("/owned-book.epub", "/owned-book.pdf")}
            result["ebooks"].update(search=True, detail=True, explicit_confirmation=len(confirms) == 2,
                                     actual_worker_transfer=True, validated_epub_pdf=True, source_bytes_preserved=True)
        elif scenario == "zlib_auth":
            choose_provider("zlibrary")
            ebook_search("Owned fixture book")
            selected_option = page.selected_option()
            assert selected_option is not None and selected_option.availability == "needs_auth"
            assert selected_option.url == "" and selected_option.downloadable is False
            assert not page.download_button.isEnabled()
            QTest.mouseClick(page.download_button, Qt.LeftButton)
            pump()
            assert not window.sched.tasks and not confirms
            assert not list(evidence.glob("worker-*.json"))
            assert not any(row["path"] == "/login" for row in requests)
            result["ebooks"].update(search=True, detail=True, no_auth_download=True, login_is_not_payload=True)
        else:
            callback_errors = []

            def source_dialog(url, save):
                observations = {}

                def drive():
                    dialog = app.activeModalWidget()
                    try:
                        assert type(dialog).__name__ == "AggregationSourcesDialog"
                        dialog.url_edit.setText(url)
                        QTest.mouseClick(dialog.fetch_button, Qt.LeftButton)
                        until(lambda: dialog.physical_active_count == 0 and dialog.pending_preview is not None)
                        assert not store.path.exists() and not window.sched.tasks
                        observations["preview_no_persist"] = True
                        if not save:
                            assert dialog.pending_preview.sources
                            assert all(not row["enabled"] and row["status"] == "needs_config"
                                       for row in dialog.pending_preview.sources)
                        QTest.mouseClick(dialog.apply_preview_button, Qt.LeftButton)
                        assert not store.path.exists() and not window.sched.tasks
                        QTest.mouseClick(dialog.save_button if save else dialog.cancel_button, Qt.LeftButton)
                    except BaseException:
                        callback_errors.append(traceback.format_exc())
                        if dialog is not None:
                            dialog.reject()

                QTimer.singleShot(10, drive)
                QTest.mouseClick(page.sources_button, Qt.LeftButton)
                pump()
                if page.controller not in controllers:
                    controllers.append(page.controller)
                assert not callback_errors, callback_errors
                assert observations.get("preview_no_persist")

            source_dialog(origin + "/source-qing", False)
            assert not store.path.exists() and not window.sched.tasks
            result["source_import"].update(preview_no_persist=True, cancel_no_persist=True)
            source_dialog(origin + "/source-config", True)
            assert store.path.is_file() and not window.sched.tasks
            persisted = SourceStore(app_dir()).load()
            assert any(row["id"] == "workflow_music" and row["enabled"] for row in persisted)
            choose_provider("workflow_music")
            music_search("Owned imported provider")
            assert not window.sched.tasks and not confirms
            result["source_import"].update(explicit_confirmation=True, persisted_registry_search=True)

        final_files = [path for path in (evidence / "downloads").rglob("*") if path.is_file()]
        assert not any(path.suffix in (".ogmedia", ".part", ".tmp") for path in final_files)
        result["saved_files"] = [dict(name=str(path.relative_to(evidence / "downloads")), bytes=path.stat().st_size,
                                     sha256=hashlib.sha256(path.read_bytes()).hexdigest()) for path in final_files]
        result["actual_file_events"] = sum(event.get("t") == "file" and event.get("status") == "ok"
                                            and not event.get("dry_run") for event in events)
        phase("window-shutdown")
        window._quitting = window._quit_force = True
        window.close()
        pump()
        until(lambda: all(controller.physical_active_count == 0 for controller in controllers))
        assert window.sched.stopped
        assert all(process.poll() is not None for process in popens)
        for process in popens:
            if hasattr(process, "_handle"):
                process._handle.Close()
        worker_rows = [json.loads(path.read_text("utf-8")) for path in evidence.glob("worker-*.json")]
        transport_rows = [json.loads(path.read_text("utf-8")) for path in evidence.glob("transport-*.json")]
        assert all(row["production_cli"] and row["private_profiles"] and row["no_native_bt"]
                   and row["exit"] == 0 and row["forbidden_attempts"] == [] for row in worker_rows)
        assert transport_rows and all(row["production_protocol"] and row["private_profiles"] and row["no_native_bt"]
                   and row["exit"] == 0 and row["forbidden_attempts"] == [] for row in transport_rows)
        assert not list(evidence.glob(".cozone-media-*.json"))
        assert not forbidden and not qt_errors and gc.isenabled()
        QTimer.singleShot(0, app.quit)
        result.update(ok=True, automatic_gc_enabled=gc.isenabled(), no_native_bt=True, private_profiles=True,
                      all_observed_processes_exited=True, controller_physical_active_final=0,
                      event_loop_exit=app.exec(), forbidden_attempts=forbidden, qt_errors=qt_errors,
                      production_workers=len(worker_rows), successful_transport_workers=len(transport_rows))
        phase("complete")
    except BaseException:
        result["traceback"] = traceback.format_exc()
        raise
    finally:
        result.update(real_worker_events=events, transport_observations=transports, http_requests=requests,
                      confirmation_observations=confirms, ffmpeg_processes=ffmpeg,
                      qt_errors=qt_errors, forbidden_attempts=forbidden)
        _save(evidence / "output-byte-manifest.json", result["saved_files"])
        _save(evidence / "result.json", result)
        if window is not None and not getattr(window, "_exit_saved", False):
            window._quitting = window._quit_force = True
            window.close()
            pump()
        for process in popens:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            if hasattr(process, "_handle"):
                process._handle.Close()
        server.shutdown()
        server.server_close()
        serving.join(3)
        assert not serving.is_alive()
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--aggregation-worker-fixture":
        raise SystemExit(_worker_fixture(sys.argv[2]))
    if len(sys.argv) == 3 and sys.argv[1] == "--aggregation-transport-fixture":
        raise SystemExit(_transport_fixture(sys.argv[2]))
    if len(sys.argv) == 4 and sys.argv[1] == "--aggregation-gui-fixture":
        raise SystemExit(_gui_fixture(sys.argv[2], sys.argv[3]))
    raise SystemExit("owned aggregation fixture entry required")
