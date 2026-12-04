"""Disposable real Chromium observations and bounded browser lifecycle regressions."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

if __name__ == "__main__" and "--browser-child" in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cozone.gui import media_capture_browser as B


@pytest.mark.parametrize("url", [
    "file:///C:/Windows/win.ini", "data:text/html,private", "javascript:alert(1)",
    "blob:https://example.com/id", "https://user:password@example.com/private.mp4",
    "http://127.0.0.1:81/", "http://[::1]/", "http://192.168.1.1/", "http://169.254.169.254/",
    "http://localhost/", "http://local.internal/", "https://example.com:0/", "https://example.com/\nprivate",
])
def test_navigation_rejects_private_schemes_credentials_and_literals(url):
    with pytest.raises(ValueError):
        B._navigation_url(url)


def test_loopback_fixture_permission_is_explicit_and_not_a_lan_permission():
    assert B._navigation_url("http://127.0.0.1:8123/a", True) == "http://127.0.0.1:8123/a"
    with pytest.raises(ValueError):
        B._navigation_url("http://192.168.1.1/", True)
    assert B._navigation_url("https://example.com/a?signature=fixture#fragment").endswith(
        "/a?signature=fixture#fragment")


def test_lite_capability_hint_does_not_import_webengine(monkeypatch, tmp_path):
    marker = tmp_path / "cozone_variant.txt"
    marker.write_text("lite", "utf-8")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(B.importlib.util, "find_spec", lambda *_: pytest.fail("lite must not probe WebEngine"))
    assert B.browser_available() is False


def test_late_notice_and_stopped_navigation_do_not_restart_capture(request):
    from tests import qt_helpers

    app = qt_helpers.qapp(request)
    widget = B.MediaCaptureBrowser()
    try:
        widget._active = True
        widget._generation = 10
        widget._root_url = "https://example.com/current"
        warnings = []
        widget.warning.connect(warnings.append)
        widget._interceptor_limit((9, "stale"))
        assert widget._active and warnings == []
        widget.stop()
        generation = widget.generation
        widget._page_navigation("https://example.com/late-redirect")
        assert not widget._active and widget.generation == generation
        widget._bridge_message(B.BRIDGE_PREFIX + json.dumps({"v": 1, "token": "old", "events": []}))
        assert widget.candidates == ()
    finally:
        widget.close_capture()
        widget.deleteLater()
        app.processEvents()


def test_stale_bridge_messages_do_not_charge_or_stop_a_new_session(request, monkeypatch):
    from tests import qt_helpers

    app = qt_helpers.qapp(request)
    widget = B.MediaCaptureBrowser()
    try:
        widget._active, widget._generation, widget._token = True, 12, "current-token"
        monkeypatch.setattr(B, "MAX_OBSERVATION_BYTES", 32)
        widget._bridge_message(B.BRIDGE_PREFIX + json.dumps({"v": 1, "token": "old-token", "events": []}))
        widget._bridge_message(B.BRIDGE_PREFIX + "x" * (B.MAX_MESSAGE_BYTES + 1))
        assert widget._active and widget._observation_bytes == 0
        widget._bridge_message(B.BRIDGE_PREFIX + json.dumps({"v": 1, "token": "current-token", "events": []}))
        assert not widget._active
    finally:
        widget.close_capture()
        widget.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("scenario", ["observations", "lifecycle"])
def test_actual_disposable_chromium_media_observation(og_tmp, scenario, request):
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
        "--disable-extensions --disable-gpu --disable-quic --force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    command = [sys.executable, "-I", "-B", "-X", "utf8", "-X", "faulthandler", str(Path(__file__).resolve()),
               "--browser-child", str(evidence), scenario]
    (evidence / "test-source.py").write_bytes(Path(__file__).read_bytes())
    with (evidence / "stdout.log").open("wb") as stdout, (evidence / "stderr.log").open("wb") as stderr:
        process = subprocess.run(command, cwd=evidence, env=env, stdout=stdout, stderr=stderr, timeout=45)
    report_path = evidence / "result.json"
    report = json.loads(report_path.read_text("utf-8")) if report_path.is_file() else {}
    assert process.returncode == 0 and report.get("ok"), (
        str(evidence) + "\n" + json.dumps(report, ensure_ascii=False)
        + "\n" + (evidence / "stderr.log").read_text("utf-8", errors="replace")[-5000:])
    assert report["off_the_record"] and report["page_before_profile"]
    assert report["event_loop_exit"] == 0 and report["no_native_account_profile"]
    parent_evidence = request.config.getoption("og_evidence_dir", default=None)
    if parent_evidence is not None:
        import hashlib

        folder = Path(parent_evidence).parent / "browser-capture"
        folder.mkdir(exist_ok=True)
        retained = folder / scenario
        retained.mkdir()
        metadata = {}
        for name in ("result.json", "stdout.log", "stderr.log", "test-source.py"):
            path = evidence / name
            raw = path.read_bytes()
            saved = retained / name
            with saved.open("xb") as stream:
                stream.write(raw)
            assert saved.read_bytes() == raw
            metadata[name] = dict(path=str(saved), bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        with (folder / (scenario + ".json")).open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(dict(schema="omnigrab.media-browser-case-link.v1", nodeid=request.node.nodeid,
                original_child_budget_seconds=45, observed=report, metadata=metadata), stream,
                ensure_ascii=False, indent=2)
            stream.write("\n")


def _child(evidence, scenario):
    import base64
    from contextlib import contextmanager
    import gc
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import time
    import traceback

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from PySide6.QtCore import QCoreApplication, QEvent, QTimer, QUrl, Qt
    QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    from PySide6 import QtWebEngineWidgets  # noqa: F401
    from PySide6.QtWidgets import QApplication
    from cozone.gui.media_capture_browser import MediaCaptureBrowser, BRIDGE_PREFIX

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    from cozone import __version__
    import hashlib

    observer = Path(__file__).resolve().parents[1] / "cozone/resources/media_observer.js"
    report = {"ok": False, "scenario": scenario, "no_native_account_profile": True,
              "version": __version__, "pid": os.getpid(), "parent_pid": os.getppid(),
              "observer_sha256": hashlib.sha256(observer.read_bytes()).hexdigest()}

    def pump():
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def until(predicate, seconds=12):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            pump()
            if predicate():
                return
            time.sleep(.01)
        raise AssertionError("bounded Chromium fixture condition timed out")

    @contextmanager
    def server(routes):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                seen.append(self.path)
                mime, body = routes.get(self.path, ("text/plain", b"not a complete media response"))
                if self.path == "/slow.json":
                    time.sleep(.3)
                if isinstance(body, str):
                    body = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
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
            assert not thread.is_alive()

    widget = None
    try:
        with server({"/cross.html": ("text/html", "<a href='/cross.srt'>cross subtitle</a>")}) as (cross, _):
            html = """<!doctype html><title>owned-media-fixture</title>
            <video src='/movie.mp4' preload='none'><track src='/captions.vtt'></video>
            <audio src='/song.m4a' preload='none'></audio><a href='/guide.pdf'>guide</a>
            <iframe src='/frame.html'></iframe><iframe src='__CROSS__/cross.html'></iframe>
            <script>
            setTimeout(()=>{let a=document.createElement('audio');a.src='/dynamic.flac';document.body.append(a)},70);
            fetch('/api.json').then(r=>r.json());
            let x=new XMLHttpRequest();x.open('GET','/xhr.json');x.send();
            fetch('/master.m3u8').then(r=>r.text());
            </script>""".replace("__CROSS__", cross)
            routes = {"/index.html": ("text/html", html),
                      "/frame.html": ("text/html", "<audio src='/frame.opus' preload='none'></audio>"),
                      "/api.json": ("application/json", '{"audio":"/fetch.aac"}'),
                      "/xhr.json": ("application/json", '{"track":"/xhr.vtt"}'),
                      "/master.m3u8": ("application/vnd.apple.mpegurl",
                          "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\n/variant.m3u8\n"),
                      "/cover.png": ("image/png", base64.b64decode(
                          "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aRyoAAAAASUVORK5CYII=")),
                      "/empty.html": ("text/html", "<!doctype html><title>empty</title>"),
                      "/slow.json": ("application/json", '{"url":"/late.mp4"}')}
            with server(routes) as (url, seen):
                widget = MediaCaptureBrowser(allow_test_loopback=True)
                widget.resize(720, 420)
                widget.show()
                snapshots, warnings, order = [], [], []
                widget.candidates_found.connect(snapshots.append)
                widget.warning.connect(warnings.append)
                assert widget.available and widget.navigate(url + "/index.html")
                profile, page = widget._profile, widget._page
                report["off_the_record"] = profile.isOffTheRecord() and profile.storageName() == ""
                assert report["off_the_record"]
                if scenario == "observations":
                    required = {"/movie.mp4", "/song.m4a", "/captions.vtt", "/guide.pdf", "/dynamic.flac",
                                "/fetch.aac", "/xhr.vtt", "/master.m3u8", "/frame.opus"}
                    from urllib.parse import urlsplit
                    until(lambda: required <= {urlsplit(candidate.url).path for candidate in widget.candidates})
                    until(lambda: any(candidate.url == cross + "/cross.srt" for candidate in widget.candidates))
                    assert any("fetch" in entry for candidate in widget.candidates for entry in candidate.evidence)
                    assert any("xhr" in entry for candidate in widget.candidates for entry in candidate.evidence)
                    assert snapshots and "/api.json" in seen and "/xhr.json" in seen
                    original = len(widget.candidates)
                    old_token = widget._token
                    widget.navigate(url + "/empty.html")
                    widget._bridge_message(BRIDGE_PREFIX + json.dumps({"v": 1, "token": old_token,
                        "source_url": url + "/index.html", "events": [{"url": url + "/stale.mp4", "kind": "video"}]}))
                    assert not any(candidate.url.endswith("stale.mp4") for candidate in widget.candidates)
                    report.update(observed_candidates=original, fetch_xhr=True, subframes=True,
                                  late_generation_refused=True)
                else:
                    until(lambda: len(widget.candidates) >= 3)
                    old_generation = widget.generation
                    widget.navigate(url + "/empty.html")
                    widget._interceptor.notice.emit((old_generation, "stale budget must not stop next page"))
                    pump()
                    assert widget._active
                    current_token = widget._token
                    widget._bridge_message(BRIDGE_PREFIX + json.dumps({"v": 1, "token": current_token,
                        "source_url": url, "events": [], "warnings": ["blob", "mse", "protected"]}))
                    assert len(warnings) >= 3
                    widget.stop()
                    assert not page.acceptNavigationRequest(
                        QUrl(url + "/index.html"), page.NavigationType.NavigationTypeOther, True)
                    before = len(widget.candidates)
                    widget._bridge_message(BRIDGE_PREFIX + json.dumps({"v": 1, "token": current_token,
                        "source_url": url, "events": [{"url": url + "/late.mp4", "kind": "video"}]}))
                    assert len(widget.candidates) == before and not widget._active
                    report.update(stale_budget_refused=True, stop_navigation_refused=True, surfaced_limitations=True)
                page.destroyed.connect(lambda: order.append("page"))
                profile.destroyed.connect(lambda: order.append("profile"))
                widget.close_capture()
                widget.deleteLater()
                widget = None
                until(lambda: "profile" in order)
                gc.collect()
                pump()
                report["page_before_profile"] = order == ["page", "profile"]
                assert report["page_before_profile"]
                QTimer.singleShot(0, app.quit)
                loop_exit = app.exec()
                assert loop_exit == 0
                report.update(ok=True, event_loop_exit=loop_exit)
    except BaseException:
        report["error"] = traceback.format_exc()
        if widget is not None:
            report["partial_candidates"] = [candidate.to_dict(redact=True) for candidate in widget.candidates]
    finally:
        if widget is not None:
            try:
                widget.close_capture()
                widget.deleteLater()
            except BaseException:
                report["cleanup_error"] = traceback.format_exc()
        for _ in range(10):
            pump()
            time.sleep(.01)
        (evidence / "result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
    return 0 if report["ok"] else 1


if __name__ == "__main__" and len(sys.argv) == 4 and sys.argv[1] == "--browser-child":
    raise SystemExit(_child(Path(sys.argv[2]), sys.argv[3]))
