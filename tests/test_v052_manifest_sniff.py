"""v0.52: HLS/DASH manifests the page never exposes to its own JavaScript.

The browser observer used to recognise a manifest only when a URL extension, a
response MIME the page script was allowed to read, or a DOM tag said so. Real
players hide all three: hls.js consumes the fetch body itself, its default
loader uses XHR arraybuffer, CDN manifests are CORS-blocked, and many sites
serve ``/play?id=…`` as application/octet-stream. Those pages produced no
candidate at all, so nothing could be handed to the download engine.

The fix adds a bounded owned-transport prefix verification. These tests pin:
* prefix classification (content first, MIME second, never a download verdict),
* the per-generation verification budget and its extensionless sub-budget,
* generation binding / stop / close lifecycle of the verification worker,
* real Chromium recognition for the six previously failing player shapes.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

if __name__ == "__main__" and "--sniff-child" in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cozone.gui import media_capture_browser as B


# ---------------------------------------------------------------- prefix classification
@pytest.mark.parametrize("prefix,mime,kind", [
    (b"#EXTM3U\n#EXT-X-VERSION:3\n", "application/octet-stream", "hls"),
    (b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nmedia.m3u8\n", "", "hls"),
    (b"\xef\xbb\xbf\r\n  #EXTM3U\n", "text/plain", "hls"),          # BOM + leading whitespace
    (b"not a manifest at all", "application/vnd.apple.mpegurl", "hls"),   # MIME is evidence too
    (b"not a manifest at all", "audio/x-mpegurl; charset=utf-8", "hls"),
    (b'<?xml version="1.0"?>\n<MPD type="static"></MPD>', "application/octet-stream", "dash"),
    (b'<!-- generated -->\n<MPD xmlns="urn:mpeg:dash:schema:mpd:2011">', "", "dash"),
    (b'<ns:MPD type="static"/>', "text/xml", "dash"),
    (b"", "application/dash+xml", "dash"),
    (b'{"code":0,"data":{"url":"/x"}}', "application/json", ""),
    (b"<!doctype html><html><body>player</body></html>", "text/html", ""),
    (b"\x00\x00\x00\x1cftypisom", "video/mp4", ""),
    (b"", "", ""),
    (None, None, ""),
])
def test_manifest_prefix_classification_is_content_and_mime_not_url(prefix, mime, kind):
    assert B._classify_manifest_prefix(prefix, mime) == kind


def test_classification_only_reads_the_bounded_prefix():
    late = b"x" * B.MAX_MANIFEST_PREFIX_BYTES + b"#EXTM3U\n"
    assert B._classify_manifest_prefix(late, "application/octet-stream") == ""
    assert B._classify_manifest_prefix(b"#EXTM3U" + b"x" * 100000, "") == "hls"


def test_manifest_shape_uses_the_path_not_the_query():
    assert B.MediaCaptureBrowser._manifest_shaped("https://cdn.example.com/hls/index.m3u8?token=a")
    assert B.MediaCaptureBrowser._manifest_shaped("https://cdn.example.com/a.MPD")
    assert not B.MediaCaptureBrowser._manifest_shaped("https://cdn.example.com/play?id=9")
    assert not B.MediaCaptureBrowser._manifest_shaped("https://cdn.example.com/x?file=a.m3u8")


# ---------------------------------------------------------------- verification worker (pure values)
def test_verify_manifests_reports_only_verified_kinds(monkeypatch):
    seen = []

    def probe(url, *, referer, cancel, timeout, allow_loopback):
        seen.append((url, referer, allow_loopback))
        if url.endswith("/json"):
            return _info(url, b'{"a":1}', "application/json")
        if url.endswith("/dead"):
            raise RuntimeError("fixture refusal")
        return _info(url, b"#EXTM3U\n#EXTINF:2,\nseg0.ts\n", "application/octet-stream")

    monkeypatch.setattr(B, "_sniff_probe", probe)
    results = B._verify_manifests([("https://a.example.com/play?id=1", "https://a.example.com/"),
                                   ("https://a.example.com/json", "https://a.example.com/"),
                                   ("https://a.example.com/dead", "https://a.example.com/"),
                                   ("https://a.example.com/hls/index.m3u8", "https://a.example.com/")],
                                  lambda: False)
    assert [(url, kind) for url, _source, kind in results] == [
        ("https://a.example.com/play?id=1", "hls"), ("https://a.example.com/hls/index.m3u8", "hls")]
    assert all(source == "https://a.example.com/" for _url, source, _kind in results)
    assert len(seen) == 4 and all(entry[2] is False for entry in seen)


def _info(url, prefix, content_type):
    from cozone.core.media_transport import ResponseInfo

    return ResponseInfo(url, content_type, len(prefix), 200, {}, prefix)


def test_verify_manifests_stops_immediately_and_honours_the_session_deadline(monkeypatch):
    calls = []

    def probe(url, **_kwargs):
        calls.append(url)
        return _info(url, b"#EXTM3U\n", "")

    monkeypatch.setattr(B, "_sniff_probe", probe)
    queue = [("https://a.example.com/%d.m3u8" % index, "https://a.example.com/") for index in range(4)]
    assert B._verify_manifests(queue, lambda: True) == [] and calls == []
    # An exhausted session budget still allows the bounded one-second floor. A
    # stop raised by the first probe discards even that result: a stopped session
    # must not publish observations.
    def probe_then_stop(url, **_kwargs):
        calls.append(url)
        raise RuntimeError("fixture stop")

    monkeypatch.setattr(B, "_sniff_probe", probe_then_stop)
    flags = iter([False, True])
    assert B._verify_manifests(queue, lambda: next(flags), session_seconds=0.0) == []
    assert calls == ["https://a.example.com/0.m3u8"]


def test_verify_manifests_retries_once_when_a_download_holds_every_request_slot(monkeypatch):
    attempts = []

    def probe(url, **_kwargs):
        attempts.append(url)
        if len(attempts) == 1:
            raise RuntimeError("媒体后台物理请求槽已满")
        return _info(url, b"#EXTM3U\n", "application/octet-stream")

    monkeypatch.setattr(B, "_sniff_probe", probe)
    monkeypatch.setattr(B, "MANIFEST_SLOT_WAIT_SECONDS", 0.05)
    results = B._verify_manifests([("https://a.example.com/play?id=1", "https://a.example.com/")], lambda: False)
    assert len(attempts) == 2 and [kind for _u, _s, kind in results] == ["hls"]


def test_verify_manifests_does_not_retry_a_permanent_refusal(monkeypatch):
    attempts = []

    def probe(url, **_kwargs):
        attempts.append(url)
        raise RuntimeError("媒体地址不是公开地址")

    monkeypatch.setattr(B, "_sniff_probe", probe)
    assert B._verify_manifests([("https://a.example.com/x.m3u8", "")], lambda: False) == []
    assert len(attempts) == 1


# ---------------------------------------------------------------- queue budget and lifecycle
def _widget(request, **kwargs):
    """An active widget whose verification pump is inert.

    The owned transport runs in a child process, so a real pump would leave this
    offline test process and resolve example.net. Queue/budget/lifecycle facts
    are asserted here; the real worker is exercised by the Chromium cases below.
    """
    import time

    from tests import qt_helpers

    app = qt_helpers.qapp(request)
    widget = B.MediaCaptureBrowser(**kwargs)
    widget._active, widget._generation = True, 1
    widget._root_url = "https://page.example.com/watch"
    widget._started = time.monotonic()
    widget._pump_manifest_sniff = lambda: None
    return app, widget


def test_extensionless_requests_cannot_spend_the_whole_verification_budget(request):
    app, widget = _widget(request)
    try:
        for index in range(20):
            widget._queue_manifest_sniff(f"https://page.example.com/api/{index}", widget._root_url)
        assert len(widget._sniff_queue) == B.MAX_PLAIN_MANIFEST_LOOKUPS
        widget._queue_manifest_sniff("https://cdn.example.com/hls/index.m3u8", widget._root_url)
        assert widget._sniff_queue[-1][0].endswith("/hls/index.m3u8")
        for index in range(20):
            widget._queue_manifest_sniff(f"https://cdn.example.com/hls/v{index}.m3u8", widget._root_url)
        assert len(widget._sniff_queue) == B.MAX_MANIFEST_LOOKUPS
    finally:
        widget.close_capture()
        widget.deleteLater()
        app.processEvents()


def test_duplicate_and_already_recognised_manifests_are_not_verified_twice(request):
    app, widget = _widget(request)
    try:
        url = "https://cdn.example.com/hls/index.m3u8"
        widget._queue_manifest_sniff(url, widget._root_url)
        widget._queue_manifest_sniff(url, widget._root_url)
        assert len(widget._sniff_queue) == 1
        widget._sniff_done.add("https://cdn.example.com/hls/done.m3u8")
        widget._queue_manifest_sniff("https://cdn.example.com/hls/done.m3u8", widget._root_url)
        assert len(widget._sniff_queue) == 1
        widget._accept_events((dict(url="https://cdn.example.com/hls/known.m3u8", kind="hls", mime="",
                                    source_url=widget._root_url, evidence="DOM"),))
        widget._queue_manifest_sniff("https://cdn.example.com/hls/known.m3u8", widget._root_url)
        assert len(widget._sniff_queue) == 1
    finally:
        widget.close_capture()
        widget.deleteLater()
        app.processEvents()


def test_segment_requests_never_reach_the_verification_queue(request):
    app, widget = _widget(request)
    try:
        for path in ("/hls/seg0.ts", "/hls/init.m4s", "/hls/key.key", "/hls/a.frag"):
            widget._on_request((1, "https://page.example.com" + path, widget._root_url, "ResourceTypeXhr"))
        assert widget._sniff_queue == [] and widget.candidates == ()
    finally:
        widget.close_capture()
        widget.deleteLater()
        app.processEvents()


def test_another_documents_manifest_is_verified_instead_of_dropped(request):
    app, widget = _widget(request)
    try:
        other = "https://player.example.net/embed"
        widget._on_request((1, "https://cdn.example.net/hls/index.m3u8", other, "ResourceTypeXhr"))
        widget._on_request((1, "https://cdn.example.net/play?id=5", other, "ResourceTypeMedia"))
        widget._on_request((1, "https://cdn.example.net/player.css", other, "ResourceTypeStylesheet"))
        assert [url for url, _source in widget._sniff_queue] == [
            "https://cdn.example.net/hls/index.m3u8", "https://cdn.example.net/play?id=5"]
        assert all(source == other for _url, source in widget._sniff_queue)
        assert widget.candidates == ()          # a queued URL is not yet an observation
    finally:
        widget.close_capture()
        widget.deleteLater()
        app.processEvents()


def test_verified_manifest_becomes_a_downloadable_hls_candidate(request, monkeypatch):
    app, widget = _widget(request)
    try:
        url = "https://cdn.example.net/play?id=5"
        widget._on_request((1, url, widget._root_url, "ResourceTypeXhr"))
        assert widget.candidates == ()          # extensionless octet-stream: no kind yet
        _install_fake_sender(widget, monkeypatch, _fake_worker(widget._generation))
        widget._on_manifest_sniff([(url, widget._root_url, "hls")], None)
        candidate = next(c for c in widget.candidates if c.url == url)
        assert candidate.kind == "hls" and candidate.downloadable
        assert "browser-request-manifest" in candidate.evidence
        assert not candidate.drm and not candidate.live and not candidate.requires_resolution
    finally:
        widget.close_capture()
        widget.deleteLater()
        app.processEvents()


def _fake_worker(generation):
    """A real FnWorker that is never started: release()/disconnect_all() use QThread APIs."""
    from cozone.gui.qthreads import FnWorker

    worker = FnWorker(lambda stopped: [])
    worker.generation = generation
    return worker


def _install_fake_sender(widget, monkeypatch, worker):
    monkeypatch.setattr(widget, "sender", lambda: worker, raising=False)
    widget._sniff_worker = worker


def test_stale_generation_results_and_errors_add_nothing(request, monkeypatch):
    app, widget = _widget(request)
    try:
        url = "https://cdn.example.net/hls/index.m3u8"
        stale = _fake_worker(widget.generation - 1)
        _install_fake_sender(widget, monkeypatch, stale)
        widget._on_manifest_sniff([(url, widget._root_url, "hls")], None)
        assert widget.candidates == ()
        current = _fake_worker(widget.generation)
        _install_fake_sender(widget, monkeypatch, current)
        widget._on_manifest_sniff([(url, widget._root_url, "hls")], "fixture failure")
        assert widget.candidates == ()
        widget._on_manifest_sniff([("https://cdn.example.net/x", widget._root_url, "video")], None)
        assert widget.candidates == ()
    finally:
        widget.close_capture()
        widget.deleteLater()
        app.processEvents()


def test_stop_and_close_retire_the_worker_and_drop_the_queue(request, monkeypatch):
    app, widget = _widget(request)
    try:
        worker = _fake_worker(widget.generation)
        cancelled = []
        worker.cancel = lambda: cancelled.append(True)
        widget._sniff_worker = worker
        widget._sniff_queue = [("https://cdn.example.net/hls/index.m3u8", widget._root_url)]
        widget.stop()
        assert cancelled == [True] and widget._sniff_worker is None and widget._sniff_queue == []
        widget._active = True
        widget._queue_manifest_sniff("https://cdn.example.net/hls/late.m3u8", widget._root_url)
        widget.close_capture()
        assert widget._sniff_queue == [] and widget._sniff_worker is None
    finally:
        widget.deleteLater()
        app.processEvents()


# ---------------------------------------------------------------- real Chromium recognition
@pytest.mark.parametrize("scenario", ["consumed", "crosscdn", "iframe"])
def test_actual_chromium_recognises_hidden_manifests(og_tmp, scenario):
    evidence = og_tmp / scenario
    evidence.mkdir()
    env = dict(os.environ)
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        folder = evidence / "isolated" / key
        folder.mkdir(parents=True)
        env[key] = str(folder)
    env["HOMEDRIVE"], env["HOMEPATH"] = os.path.splitdrive(env["HOME"])
    env.update(QT_QPA_PLATFORM="offscreen", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
        QTWEBENGINE_REMOTE_DEBUGGING="0", HTTP_PROXY="", HTTPS_PROXY="", ALL_PROXY="", NO_PROXY="127.0.0.1,localhost",
        QTWEBENGINE_CHROMIUM_FLAGS="--disable-background-networking --disable-component-update --disable-sync "
        "--disable-extensions --disable-gpu --disable-quic --autoplay-policy=no-user-gesture-required "
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    command = [sys.executable, "-I", "-B", "-X", "utf8", "-X", "faulthandler", str(Path(__file__).resolve()),
               "--sniff-child", str(evidence), scenario]
    (evidence / "test-source.py").write_bytes(Path(__file__).read_bytes())
    with (evidence / "stdout.log").open("wb") as stdout, (evidence / "stderr.log").open("wb") as stderr:
        process = subprocess.run(command, cwd=evidence, env=env, stdout=stdout, stderr=stderr, timeout=120)
    report_path = evidence / "result.json"
    report = json.loads(report_path.read_text("utf-8")) if report_path.is_file() else {}
    assert process.returncode == 0 and report.get("ok"), (
        str(evidence) + "\n" + json.dumps(report, ensure_ascii=False)
        + "\n" + (evidence / "stderr.log").read_text("utf-8", errors="replace")[-5000:])
    for name, row in report["cases"].items():
        assert row["kind"] == "hls", (name, row)
        assert row["downloadable"], (name, row)
    assert report["budget_bounded"] and report["no_worker_left"]


def _child(evidence, scenario):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import time
    import traceback
    from urllib.parse import urlsplit

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from PySide6.QtCore import QCoreApplication, QEvent, QTimer, Qt
    QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    from PySide6 import QtWebEngineWidgets  # noqa: F401
    from PySide6.QtWidgets import QApplication
    from cozone.gui import qthreads
    from cozone.gui.media_capture_browser import MAX_MANIFEST_LOOKUPS, MediaCaptureBrowser

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    report = {"ok": False, "scenario": scenario, "cases": {}, "pid": os.getpid()}

    def pump():
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def settle(seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            pump()
            time.sleep(0.01)

    def until(predicate, seconds=25):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            pump()
            if predicate():
                return True
            time.sleep(0.01)
        return False

    playlist = ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n"
                "#EXTINF:2.0,\n/hls/seg0.ts\n#EXTINF:2.0,\n/hls/seg1.ts\n#EXT-X-ENDLIST\n")
    # Every page here hides the manifest from the page's own observers: the body
    # is consumed by the player, the loader uses arraybuffer, or the response is
    # CORS-blocked. Only the request layer plus the owned probe can find it.
    pages = {
        "consumed": """<!doctype html><title>consumed</title><video id=v muted></video><script>
        const ms=new MediaSource(); document.getElementById('v').src=URL.createObjectURL(ms);
        fetch('/play?id=1').then(async r=>{const rd=r.body.getReader();
            while(true){const p=await rd.read(); if(p.done)break;}});
        const x=new XMLHttpRequest(); x.open('GET','/play?id=2');
        x.responseType='arraybuffer'; x.send();
        </script>""",
        "crosscdn": """<!doctype html><title>crosscdn</title><video id=v muted></video><script>
        const ms=new MediaSource(); document.getElementById('v').src=URL.createObjectURL(ms);
        fetch('__CDN__/hls/index.m3u8').then(r=>r.text()).catch(()=>{});
        fetch('__CDN__/play?id=3').then(r=>r.text()).catch(()=>{});
        </script>""",
        "iframe": """<!doctype html><title>iframe</title>
        <iframe src='__CDN__/player.html' width=480 height=270></iframe>""",
    }
    wanted = {"consumed": ("/play?id=1", "/play?id=2"),
              "crosscdn": ("/hls/index.m3u8", "/play?id=3"),
              "iframe": ("/hls/index.m3u8",)}
    player_html = """<!doctype html><title>inner</title><video id=v muted></video><script>
    const ms=new MediaSource(); document.getElementById('v').src=URL.createObjectURL(ms);
    fetch('/hls/index.m3u8').then(r=>r.text());
    </script>"""

    class Handler(BaseHTTPRequestHandler):
        cors = True

        def log_message(self, *_):
            pass

        def do_GET(self):
            path = self.path
            if path.startswith("/page/"):
                mime, body = "text/html", pages[scenario].encode()
            elif path == "/player.html":
                mime, body = "text/html", player_html.encode()
            elif path in ("/hls/index.m3u8", "/play?id=1", "/play?id=2", "/play?id=3"):
                mime = ("application/vnd.apple.mpegurl" if path.endswith(".m3u8")
                        else "application/octet-stream")
                body = playlist.encode()
            elif path.startswith("/hls/seg"):
                mime, body = "video/mp2t", (bytes([0x47, 0x40, 0x00, 0x10]) + bytes(184)) * 32
            else:
                mime, body = "text/plain", b"fixture"
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            if self.cors:
                self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    class NoCors(Handler):
        cors = False

    servers = []

    def serve(handler=Handler):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        httpd.daemon_threads = True
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        servers.append((httpd, thread))
        return httpd.server_port

    widget = None
    try:
        port = serve()
        # Cross-origin by port on the literal loopback IP: "localhost" is a
        # non-public hostname the product refuses, which would mask the case.
        cdn_port = serve(NoCors if scenario == "crosscdn" else Handler)
        base, cdn = f"http://127.0.0.1:{port}", f"http://127.0.0.1:{cdn_port}"
        pages[scenario] = pages[scenario].replace("__CDN__", cdn)
        widget = MediaCaptureBrowser(allow_test_loopback=True)
        widget.resize(720, 420)
        widget.show()
        warnings = []
        widget.warning.connect(warnings.append)
        assert widget.available and widget.navigate(f"{base}/page/{scenario}")
        paths = wanted[scenario]
        assert until(lambda: all(any(urlsplit(c.url).path + ("?" + urlsplit(c.url).query if urlsplit(c.url).query
                                                            else "") == path and c.kind == "hls"
                                     for c in widget.candidates) for path in paths)), (
            "manifest not recognised: " + json.dumps([c.to_dict(redact=True) for c in widget.candidates]))
        for path in paths:
            candidate = next(c for c in widget.candidates
                             if urlsplit(c.url).path + ("?" + urlsplit(c.url).query if urlsplit(c.url).query else "")
                             == path)
            report["cases"][path] = {"kind": candidate.kind, "downloadable": candidate.downloadable,
                                     "evidence": list(candidate.evidence), "drm": candidate.drm,
                                     "live": candidate.live}
        report["budget_bounded"] = len(widget._sniff_pending) <= MAX_MANIFEST_LOOKUPS
        report["warnings"] = warnings
        # Stop must retire the verification worker without leaving a QThread behind.
        widget.stop()
        settle(0.5)
        report["no_worker_left"] = widget._sniff_worker is None and qthreads.orphans() == 0
        widget.close_capture()
        widget.deleteLater()
        widget = None
        settle(0.3)
        QTimer.singleShot(0, app.quit)
        assert app.exec() == 0
        report["ok"] = True
    except BaseException:
        report["error"] = traceback.format_exc()
        if widget is not None:
            report["partial"] = [c.to_dict(redact=True) for c in widget.candidates]
    finally:
        if widget is not None:
            try:
                widget.close_capture()
                widget.deleteLater()
            except BaseException:
                report["cleanup_error"] = traceback.format_exc()
        for httpd, thread in servers:
            httpd.shutdown()
            httpd.server_close()
            thread.join(3)
        for _ in range(10):
            pump()
            time.sleep(0.01)
        (evidence / "result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
    return 0 if report["ok"] else 1


if __name__ == "__main__" and len(sys.argv) == 4 and sys.argv[1] == "--sniff-child":
    raise SystemExit(_child(Path(sys.argv[2]), sys.argv[3]))
