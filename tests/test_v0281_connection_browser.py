"""Real disposable Chromium authentication and queue-granted file transfers."""
from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys

import pytest

if __name__ == "__main__" and "--browser-child" in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cozone.gui import collection_connection_browser as B


@pytest.mark.parametrize("url", ["https://127.1/a", "https://0x7f.0.0.1/a", "https://0177.0.0.1/a",
    "https://192.168.1.1/a", "http://example.com/a", "file:///C:/private", "blob:https://example.com/a",
    "https://user:secret@example.com/a", "https://example.com:0/a"])
def test_production_address_rejects_private_or_ambiguous_schemes(url):
    with pytest.raises(ValueError):
        B._url(url)


def test_fixture_origin_is_exact_and_not_a_general_private_network_permission():
    origin = B._fixture_origin("http://127.0.0.1:8123")
    assert B._url(origin + "/fixture", origin)[1] == origin
    for other in ("http://127.0.0.1:8124/a", "http://192.168.1.1:8123/a"):
        with pytest.raises(ValueError):
            B._url(other, origin)


@pytest.mark.parametrize("name", ["CON", "aux.part", "NUL.pdf", "com1", "LPT9.tmp", "../payload", "payload."])
def test_stage_basename_rejects_devices_and_path_components(name):
    with pytest.raises(ValueError):
        B._stage_name(name)


def test_stage_directory_rejects_unc_before_filesystem_access(monkeypatch):
    monkeypatch.setattr(Path, "lstat", lambda *_: pytest.fail("must not probe UNC/device paths"))
    with pytest.raises(ValueError):
        B._directory(r"\\untrusted.invalid\share\stage")


@pytest.mark.parametrize("url", ["https://evil.example/file.flac", "https://upload.wikimedia.org.evil.example/file.flac",
    "http://upload.wikimedia.org/file.flac", "https://upload.wikimedia.org:444/file.flac",
    "https://name:secret@upload.wikimedia.org/file.flac", "https://127.0.0.1/file.flac"])
def test_browser_file_policy_rejects_unknown_or_unsafe_cdn(url):
    from types import SimpleNamespace
    from cozone.core.collection_connection import connection_presets
    preset = next(p for p in connection_presets("music") if p.id == "commons-music-account")
    holder = SimpleNamespace(preset=preset, _origin="https://commons.wikimedia.org", _test_origin="")
    with pytest.raises(ValueError):
        B.BrowserConnectionWidget._file_url(holder, url)


def test_known_cdn_is_file_only_and_source_json_cannot_expand_it():
    from dataclasses import replace
    from types import SimpleNamespace
    from cozone.core.collection_connection import connection_presets
    preset = next(p for p in connection_presets("music") if p.id == "commons-music-account")
    holder = SimpleNamespace(preset=preset, _origin="https://commons.wikimedia.org", _test_origin="")
    url = "https://upload.wikimedia.org/wikipedia/commons/owned.flac"
    assert B.BrowserConnectionWidget._file_url(holder, url) == url
    with pytest.raises(ValueError):
        B.BrowserConnectionWidget._same_origin(holder, url)
    holder.preset = replace(preset, file_hosts=("evil.example",))
    with pytest.raises(ValueError):
        B.BrowserConnectionWidget._file_url(holder, "https://evil.example/owned.flac")


@pytest.mark.parametrize("scenario", ["authorization", "scope", "cancel_lineage", "parallel", "public_cdn"])
def test_real_browser_account_session_and_owned_download(og_tmp, scenario, request):
    evidence = og_tmp / scenario
    evidence.mkdir()
    env = dict(os.environ)
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        folder = evidence / "isolated" / key
        folder.mkdir(parents=True)
        env[key] = str(folder)
    env["HOMEDRIVE"], env["HOMEPATH"] = os.path.splitdrive(env["HOME"])
    env.update(QT_QPA_PLATFORM="offscreen", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
        QTWEBENGINE_REMOTE_DEBUGGING="0", HTTP_PROXY="", HTTPS_PROXY="", ALL_PROXY="",
        NO_PROXY="127.0.0.1,localhost", QTWEBENGINE_CHROMIUM_FLAGS="--disable-background-networking "
        "--disable-component-update --disable-sync --disable-extensions --disable-gpu --disable-quic "
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    command = [sys.executable, "-I", "-B", "-X", "utf8", "-X", "faulthandler", str(Path(__file__).resolve()),
               "--browser-child", str(evidence), scenario]
    with (evidence / "stdout.log").open("wb") as out, (evidence / "stderr.log").open("wb") as err:
        process = subprocess.run(command, cwd=evidence, env=env, stdout=out, stderr=err, timeout=55)
    report = json.loads((evidence / "result.json").read_text("utf-8"))
    (evidence / "test-source.py").write_bytes(Path(__file__).read_bytes())
    (evidence / "child-exit.json").write_text(json.dumps(dict(command=command,returncode=process.returncode,
        budget_seconds=55),ensure_ascii=False,indent=2),encoding="utf-8")
    parent = request.config.getoption("og_evidence_dir", default=None)
    if parent is not None:
        retained = Path(parent).parent / "connection-browser" / scenario
        retained.mkdir(parents=True)
        pins = {}
        for name in ("result.json", "stdout.log", "stderr.log", "test-source.py", "child-exit.json"):
            raw = (evidence / name).read_bytes()
            target = retained / name
            with target.open("xb") as stream: stream.write(raw)
            assert target.read_bytes() == raw
            pins[name] = dict(path=str(target),bytes=len(raw),sha256=hashlib.sha256(raw).hexdigest())
        (retained / "witness.json").write_text(json.dumps(dict(nodeid=request.node.nodeid,
            original_evidence=str(evidence),observed=report,metadata=pins),ensure_ascii=False,indent=2),encoding="utf-8")
    assert process.returncode == 0 and report.get("ok"), str(evidence) + "\n" + json.dumps(report, ensure_ascii=False)
    assert report["off_the_record"] and report["page_before_profile"] and report["no_external_profile"]


def _child(evidence, scenario):
    import gc
    import hashlib
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from types import SimpleNamespace
    import secrets
    import threading
    import time
    import traceback
    from urllib.parse import urlsplit

    from PySide6.QtCore import QCoreApplication, QEvent, QUrl, Qt
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    from PySide6 import QtWebEngineWidgets  # noqa: F401
    from PySide6.QtWidgets import QApplication
    from tests.test_v028_ebook_validation import pdf_bytes
    from cozone.core.ebook_validation import validate_ebook_file

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    cookie = "owned_" + secrets.token_hex(12)
    payload = pdf_bytes()
    payload_b = payload.replace(b"0 0 300 300", b"0 0 400 400")
    stop = threading.Event()
    observed = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, mime, body, *, attachment=False, status=200, headers=()):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            if attachment:
                self.send_header("Content-Disposition", 'attachment; filename="owned.pdf"')
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            body = self.rfile.read(min(int(self.headers.get("Content-Length", "0")), 1024))
            observed.append(("POST", self.path, False))
            if self.path == "/login":
                self.send("text/html", b"", status=303,
                    headers=(("Set-Cookie", "og_auth=" + cookie + "; Path=/; HttpOnly; SameSite=Lax"),
                             ("Location", "/private.html")))
            elif self.path == "/post.pdf":
                stop.wait(.6)
                self.send("application/pdf", payload, attachment=True)
            else:
                self.send("text/plain", b"missing", status=404)

        def do_GET(self):
            auth = "og_auth=" + cookie in self.headers.get("Cookie", "")
            observed.append(("GET", self.path.split("?")[0], auth))
            path = urlsplit(self.path).path
            if path == "/login.html":
                self.send("text/html", b'<!doctype html><title>Owned login</title><form method="post" action="/login">'
                    b'<input name="synthetic"><button>Login</button></form>')
            elif path == "/private.html":
                if not auth:
                    self.send("text/html", b"not logged in", status=401)
                else:
                    self.send("text/html", b'<!doctype html><title>Owned book</title>'
                        b'<a id="download" href="/private.pdf" download="owned.pdf">Owned PDF</a>')
            elif path == "/private.pdf":
                self.send("application/pdf" if auth else "text/html", payload if auth else b"<html>login required</html>", attachment=auth)
            elif path == "/public.html":
                self.send("text/html", b'<!doctype html><title>Public</title><a id="download" href="/public.pdf" download="owned.pdf">PDF</a>'
                    b'<form method="post" action="/post.pdf"><button>POST download</button></form>')
            elif path == "/many.html":
                body = "<!doctype html><title>Many signed links</title>" + "".join(
                    f'<a href="/public.pdf?index={n}&amp;signature={"s" * 5000}">Owned {n}</a>' for n in range(80))
                self.send("text/html", body.encode())
            elif path in ("/delayed.pdf", "/delayed-noise.pdf"):
                stop.wait(3 if path == "/delayed-noise.pdf" else .6)
                self.send("application/pdf", payload, attachment=True)
            elif path.startswith("/noise/"):
                self.send("text/plain", b"", status=204)
            elif path == "/public.pdf":
                self.send("application/pdf", payload_b, attachment=True)
            elif path == "/slow.pdf":
                body = payload + b"\n" * (3 * 1024 * 1024)
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", 'attachment; filename="slow.pdf"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    for start in range(0, len(body), 16384):
                        if stop.is_set():
                            break
                        self.wfile.write(body[start:start + 16384]); self.wfile.flush()
                        time.sleep(.01)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            else:
                self.send("text/plain", b"not found", status=404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = "http://127.0.0.1:" + str(server.server_port)
    preset = SimpleNamespace(id="owned", name="Owned", kind="ebooks", provider_id="owned",
        homepage=origin + "/login.html", login_url=origin + "/login.html", requires_login=True,
        identity_verified=False, description="Owned test only")
    widget = None
    report = dict(ok=False, scenario=scenario, no_external_profile=True,child_pid=os.getpid(),parent_pid=os.getppid(),
        test_source_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        browser_source_sha256=hashlib.sha256(Path(B.__file__).read_bytes()).hexdigest())

    def pump():
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def until(condition, seconds=12):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            pump()
            if condition():
                return
            time.sleep(.005)
        raise AssertionError("bounded real browser condition timed out")

    def stage(name):
        value = evidence / name
        value.mkdir()
        return value

    try:
        public_cdn = scenario == "public_cdn"
        if public_cdn:
            from cozone.core.collection_connection import connection_presets
            preset = next(p for p in connection_presets("music") if p.id == "commons-music-account")
        widget = B.BrowserConnectionWidget(preset, test_origin="" if public_cdn else origin)
        widget.resize(720, 420)
        widget.show()
        done, progress, links, offered, notices, closed, order = [], [], [], [], [], [], []
        widget.transfer_finished.connect(lambda job, result: done.append((job, result)))
        widget.transfer_progress.connect(lambda *values: progress.append(values))
        widget.links_ready.connect(links.append)
        widget.download_offered.connect(offered.append)
        widget.notice.connect(notices.append)
        widget.closed.connect(lambda: closed.append(True))
        loaded = []
        if public_cdn:
            actual_url = ("https://upload.wikimedia.org/wikipedia/commons/4/44/Bach_Astier_15.flac"
                "?utm_source=commons.wikimedia.org&utm_campaign=imageinfo&utm_content=original")
            public_output = stage("public_cdn")
            # No login page, fixture response, Cookie export or previous file
            # is used. This is a new native Chromium HTTPS download.
            widget.start_transfer("public-cdn", actual_url, public_output, "payload.part", 2 * 1024 * 1024)
        else:
            widget.navigate(origin + "/login.html")
            widget._page.loadFinished.connect(lambda ok: loaded.append((widget._page.url().path(), ok)))
            until(lambda: ("/login.html", True) in loaded)
        profile, page = widget._profile, widget._page
        report["off_the_record"] = profile.isOffTheRecord() and profile.storageName() == ""
        assert report["off_the_record"]
        page.destroyed.connect(lambda: order.append("page"))
        profile.destroyed.connect(lambda: order.append("profile"))

        if public_cdn:
            from importlib.metadata import distribution
            from cozone.core.audio_quality import AudioQuality
            from cozone.core.collection_validation import validate_collection_file
            until(lambda: done, seconds=35)
            assert done[-1][1]["ok"] and done[-1][1]["accepted"]
            output = public_output / "payload.part"
            raw = output.read_bytes()
            assert len(raw) == 587565
            assert hashlib.sha256(raw).hexdigest() == "609e94d7b4475b0a213b12458732e56a3db4c306b9e6a9a94712be9ebb549542"
            dist = distribution("imageio-ffmpeg")
            binaries = [Path(dist.locate_file(p)).resolve() for p in dist.files or ()
                        if str(p).replace("\\", "/").startswith("imageio_ffmpeg/binaries/") and str(p).endswith(".exe")]
            assert len(binaries) == 1
            ffmpeg = binaries[0]
            assert hashlib.sha256(ffmpeg.read_bytes()).hexdigest() == "2ce797a0f88d7f067180338fb227f7b1928ea727bd9a4d7a1d022f7c52af71a3"
            intent = dict(version=1,kind="music",provider_id="commons",item_id="38902824",option_id="original-flac",
                title="Bach Astier 15",format="flac",lossless_only=True,
                quality=AudioQuality(codec="flac",container="flac",lossless=True).to_dict(),
                availability="public",drm=False,recording_id="",
                source_url="https://commons.wikimedia.org/wiki/File:Bach_Astier_15.flac")
            quality = validate_collection_file(output,intent,ffmpeg=str(ffmpeg))
            assert quality.verified and quality.lossless and quality.sample_rate == 44100 and quality.bit_depth == 16
            assert output.read_bytes() == raw
            with pytest.raises(ValueError):
                widget.navigate(actual_url)
            assert observed == []
            report.update(network_is_public_not_fixture=True,authenticated_account_used=False,
                source_license="CC-BY-SA-4.0",source_bytes=len(raw),source_sha256=hashlib.sha256(raw).hexdigest(),
                actual_audio_quality=quality.to_dict(),full_native_decode_passed=True,
                official_cdn_file_allowed_but_not_top_navigation=True,fixture_responses_used=False)
        elif scenario == "authorization":
            noauth = stage("noauth")
            widget.start_transfer("unauthenticated", origin + "/private.pdf", noauth, "payload.part", 1024 * 1024)
            until(lambda: any(job == "unauthenticated" for job, _ in done))
            assert not done[-1][1]["ok"] and not list(noauth.iterdir())
            widget._page.runJavaScript("document.querySelector('input').value='owned';document.forms[0].requestSubmit()")
            until(lambda: ("/private.html", True) in loaded and any(x[1] == "/private.html" and x[2] for x in observed))
            widget.collect_links()
            until(lambda: links)
            assert links[-1]["links"][0]["url"] == origin + "/private.pdf"
            widget._page.runJavaScript("document.getElementById('download').click()")
            until(lambda: offered)
            assert offered[-1]["format"] == "pdf" and len(done) == 1 and not widget.active_job_id
            output = stage("authorized")
            widget.start_transfer("authorized", offered[-1]["url"], output, "payload.part", 1024 * 1024)
            until(lambda: any(job == "authorized" for job, _ in done))
            actual = done[-1][1]
            assert actual["ok"] and actual["accepted"] and actual["terminal_confirmed"]
            path = output / "payload.part"
            assert path.read_bytes() == payload
            assert validate_ebook_file(path, "pdf") == ".pdf"
            assert any(x[1] == "/private.pdf" and x[2] for x in observed)
            report.update(actual_cookie_authenticated_transfer=True, source_bytes=path.stat().st_size,
                source_sha256=hashlib.sha256(path.read_bytes()).hexdigest(), real_pdf_validation=True,
                login_html_not_saved=True, unarmed_offered_not_downloaded=True)
        elif scenario == "scope":
            with pytest.raises(ValueError):
                widget.navigate("http://127.0.0.1:1/cross-origin")
            widget.navigate(origin + "/public.html")
            until(lambda: ("/public.html", True) in loaded)
            widget._page.runJavaScript("document.forms[0].submit()")
            until(lambda: any(x[0] == "POST" and x[1] == "/post.pdf" for x in observed))
            widget._page.runJavaScript("fetch('/post.pdf').catch(()=>{})")
            until(lambda: any(x[0] == "GET" and x[1] == "/post.pdf" for x in observed))
            for _ in range(90): pump();time.sleep(.01)
            assert not offered and not done
            widget.navigate(origin + "/many.html")
            until(lambda: ("/many.html", True) in loaded)
            widget.collect_links()
            until(lambda: links)
            assert links[-1]["truncated"] and 0 < len(links[-1]["links"]) < 80
            assert len(json.dumps(links[-1]).encode()) <= B.MAX_SNAPSHOT_BYTES
            oversized = stage("oversized")
            widget.start_transfer("oversized", origin + "/slow.pdf", oversized, "payload.part", 1024)
            until(lambda: done)
            assert not done[-1][1]["ok"] and not list(oversized.iterdir())
            report.update(cross_origin_navigation_refused=True, post_download_not_replayed=True,
                          signed_links_bounded_and_retained=True, oversized_not_accepted=True)
        elif scenario == "cancel_lineage":
            first = stage("delayedA")
            widget.start_transfer("delayed-A", origin + "/delayed.pdf", first, "payload.part", 1024 * 1024)
            until(lambda: any(x[1] == "/delayed.pdf" for x in observed))
            widget.cancel_transfer("delayed-A")
            until(lambda: any(job == "delayed-A" for job, _ in done))
            second = stage("correctB")
            widget.start_transfer("new-B", origin + "/public.pdf", second, "payload.part", 1024 * 1024)
            until(lambda: any(job == "new-B" for job, _ in done))
            assert done[-1][1]["ok"] and (second / "payload.part").read_bytes() == payload_b
            assert not list(first.iterdir())
            active = stage("active_cancel")
            widget.start_transfer("active", origin + "/slow.pdf", active, "payload.part", 8 * 1024 * 1024)
            until(lambda: any(x[0] == "active" and x[1] > 0 for x in progress))
            widget.cancel_transfer("active")
            until(lambda: any(job == "active" for job, _ in done))
            assert done[-1][1]["cancelled"] and not done[-1][1]["ok"] and done[-1][1]["terminal_confirmed"]
            final = stage("close_cancel")
            widget.start_transfer("close-active", origin + "/slow.pdf", final, "payload.part", 8 * 1024 * 1024)
            until(lambda: any(x[0] == "close-active" and x[1] > 0 for x in progress))
            widget.close_connection()
            until(lambda: closed)
            assert done[-1][0] == "close-active" and done[-1][1]["cancelled"]
            report.update(cancelled_attempt_cannot_capture_next_job=True, active_cancel_terminal=True,
                          close_waited_for_transfer_terminal=True)
        else:
            first, second = stage("parallelA"), stage("parallelB")
            delayed_url = origin + "/delayed-noise.pdf"
            widget.start_transfer("parallel-A", delayed_url, first, "payload.part", 1024 * 1024)
            until(lambda: any(x[1] == "/delayed-noise.pdf" for x in observed))
            widget.start_transfer("parallel-B", origin + "/public.pdf", second, "payload.part", 1024 * 1024)
            assert set(widget.active_job_ids) == {"parallel-A", "parallel-B"}
            widget._page.runJavaScript("for(let n=0;n<280;n++) fetch('/noise/'+n).catch(()=>{});")
            until(lambda: widget._interceptor.method_for(delayed_url) == b"")
            until(lambda: len(done) == 2)
            by_id = dict(done)
            assert by_id["parallel-A"]["ok"] and by_id["parallel-B"]["ok"]
            assert (first / "payload.part").read_bytes() == payload
            assert (second / "payload.part").read_bytes() == payload_b
            assert not widget.active_job_ids
            report.update(parallel_jobs_accepted_and_saved_separately=True,
                          slow_armed_get_survived_method_cache_eviction=True,
                          first_payload_sha256=hashlib.sha256(payload).hexdigest(),
                          second_payload_sha256=hashlib.sha256(payload_b).hexdigest())
        if not closed:
            widget.close_connection()
            until(lambda: closed)
        until(lambda: "profile" in order)
        report["page_before_profile"] = order.index("page") < order.index("profile")
        assert report["page_before_profile"]
        widget.deleteLater()
        widget = None
        for _ in range(5): pump()
        gc.collect();pump()
        report.update(ok=True, transfer_reports=[result for _, result in done], method_observations=observed,
                      all_browsers_closed=True)
    except BaseException:
        report["error"] = traceback.format_exc()
    finally:
        report["method_observations"] = observed
        if widget is not None:
            widget.close_connection()
            for _ in range(30): pump();time.sleep(.01)
            widget.deleteLater();pump()
        stop.set()
        server.shutdown();server.server_close();thread.join(3)
        report["server_stopped"] = not thread.is_alive()
        (evidence / "result.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    return 0 if report["ok"] else 1


if __name__ == "__main__" and len(sys.argv) == 4 and sys.argv[1] == "--browser-child":
    raise SystemExit(_child(Path(sys.argv[2]), sys.argv[3]))
