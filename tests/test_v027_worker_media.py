"""Explicit captured-media consent survives the real worker routing boundary.

The recorder engine isolates routing from the separately tested media transport.
The subprocess case uses a real loopback HTTP transfer and actual worker events;
it does not claim coverage of the anonymous transport's SSRF/TLS policy.
"""
from __future__ import annotations

import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from cozone.core.bt_policy import BT_REMOVED_MESSAGE
from cozone.core.events import Emitter, parse_line
from cozone.core.media_admission import create_media_spec
from cozone.core.media_discovery import make_candidate
from cozone.core.models import TaskOptions, TaskSpec

ROOT = Path(__file__).resolve().parents[1]
SECRET = "not-a-real-signature"
MAGNET = "magnet:?xt=urn:btih:" + "ab" * 20


@pytest.fixture(autouse=True)
def _bt_gate_closed():
    """v0.44: the magnet refusal pinned here is the gate-closed behaviour; the default gate is open now."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(False)
    yield
    bt_policy.override_bt_enabled(None)


def captured(tmp_path, url, kind="audio"):
    candidate = make_candidate(url, kind=kind, mime={"audio": "audio/mp4", "hls": "application/x-mpegurl",
        "dash": "application/dash+xml"}.get(kind, "video/mp4"), evidence=("browser-request",))
    assert candidate is not None
    return create_media_spec(candidate, str(tmp_path / "destination"), selected=True)


def events(buffer):
    return [event for line in buffer.getvalue().splitlines() if (event := parse_line(line))]


@pytest.fixture(autouse=True)
def isolated_worker(fresh_appdata, monkeypatch):
    from cozone.core import worker

    monkeypatch.setattr(worker, "_find_ffmpeg", lambda _spec: None)


def recorded(monkeypatch, spec):
    from cozone import engines
    from cozone.core import worker

    calls = []
    monkeypatch.setattr(engines, "get_engine", lambda platform: SimpleNamespace(run=lambda own, _em: calls.append(
        (platform, own.platform, own.kind, own.url, copy.deepcopy(own.options.media)))))
    buffer = io.StringIO()
    worker.run_worker(spec, Emitter(buffer))
    return events(buffer), calls


@pytest.mark.parametrize("url", [
    "https://www.instagram.com/media/opaque?token=" + SECRET,
    "https://b23.tv/opaque-media?token=" + SECRET,
    "https://media.example.invalid/opaque?token=" + SECRET,
    "https://media.example.invalid/opaque?url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3Dwrong",
])
def test_explicit_media_keeps_payload_url_and_sites_identity_before_page_routing(monkeypatch, tmp_path, url):
    from cozone.core import router, worker

    spec = captured(tmp_path, url)
    original = spec.to_dict()

    def forbidden(*_args, **_kwargs):
        pytest.fail("explicit selected payload must not enter webpage classify/unwrap/short-link resolution")

    monkeypatch.setattr(worker, "classify", forbidden)
    monkeypatch.setattr(worker, "resolve_short", forbidden)
    monkeypatch.setattr(router, "unwrap_share_url", forbidden)
    rows, calls = recorded(monkeypatch, spec)
    assert calls == [("sites", "sites", "single", url, original["options"]["media"])]
    assert spec.to_dict() == original
    assert not [row for row in rows if row["t"] == "error"]
    assert rows[-1]["t"] == "done"
    assert SECRET not in json.dumps(rows, ensure_ascii=False)


@pytest.mark.parametrize("kind", ["hls", "dash"])
def test_stream_intent_reaches_sites_without_becoming_a_webpage(monkeypatch, tmp_path, kind):
    spec = captured(tmp_path, "https://media.example.invalid/playlist?token=" + SECRET, kind)
    rows, calls = recorded(monkeypatch, spec)
    assert calls and calls[0][:4] == ("sites", "sites", "single", spec.url)
    assert calls[0][4]["candidate"]["kind"] == kind
    assert not [row for row in rows if row["t"] == "error"]


@pytest.mark.parametrize("damage", ["unselected", "version", "url", "cookie", "platform", "kind", "drm", "live"])
def test_invalid_nonempty_media_intent_refuses_before_engine_or_path(monkeypatch, tmp_path, damage):
    spec = captured(tmp_path, "https://www.youtube.com/watch?v=unchanged")
    if damage == "unselected":
        spec.options.media["selected"] = False
    elif damage == "version":
        spec.options.media["version"] = 2
    elif damage == "url":
        spec.url += "&different=1"
    elif damage == "cookie":
        spec.cookies = {"file": "must-not-be-read"}
    elif damage == "platform":
        spec.platform = "youtube"
    elif damage == "kind":
        spec.kind = "profile"
    else:
        spec.options.media["candidate"][damage] = True
    rows, calls = recorded(monkeypatch, spec)
    assert calls == []
    errors = [row for row in rows if row["t"] == "error"]
    assert len(errors) == 1 and errors[0]["kind"] == "unsupported"
    assert not Path(spec.out_dir).exists()


def test_plain_sites_builtin_url_keeps_its_original_owner_refusal(monkeypatch, tmp_path):
    from cozone.core import worker

    spec = TaskSpec("https://www.instagram.com/nasa/", "sites", "single", str(tmp_path / "absent"))
    rows, calls = recorded(monkeypatch, spec)
    assert calls == []
    assert [(row["kind"], row["msg"]) for row in rows if row["t"] == "error"] == [
        ("permanent", worker.SITES_BUILTIN.format(label="Instagram"))]
    assert not Path(spec.out_dir).exists()


def test_plain_sites_concrete_match_still_uses_the_existing_matcher(monkeypatch, tmp_path):
    from cozone.core import sites

    url = "https://www.example.invalid/work/one"
    asked = []
    monkeypatch.setattr(sites, "match", lambda value: asked.append(value) or sites.SiteMatch(
        value, "ok", site="example.invalid", kernel="yt-dlp", kind="single"))
    rows, calls = recorded(monkeypatch, TaskSpec(url, "sites", "single", str(tmp_path)))
    assert asked == [url] and calls[0][:4] == ("sites", "sites", "single", url)
    assert calls[0][4] == {} and not [row for row in rows if row["t"] == "error"]


@pytest.mark.parametrize("payload", [{"selected": False, "Authorization": "synthetic-rejected"}, None,
                                    False, [], "invalid-intent"])
def test_invalid_serialized_media_keeps_refusal_instead_of_ordinary_direct_download(monkeypatch, tmp_path, payload):
    raw = TaskSpec("https://media.example.invalid/file.mp3", "sites", "single", str(tmp_path / "absent")).to_dict()
    raw["options"]["media"] = payload
    spec = TaskSpec.from_json(json.dumps(raw))
    assert spec.options.media and spec.options.media.get("selected") is False
    assert "synthetic-rejected" not in spec.to_json()
    rows, calls = recorded(monkeypatch, spec)
    assert calls == []
    assert [row["kind"] for row in rows if row["t"] == "error"] == ["unsupported"]
    assert not Path(spec.out_dir).exists()


@pytest.mark.parametrize("platform,url", [("sites", MAGNET), ("bt", "https://media.example.invalid/file.m4a")])
def test_media_dictionary_cannot_bypass_removed_bt_before_validator(monkeypatch, tmp_path, platform, url):
    from cozone.core import media_admission

    monkeypatch.setattr(media_admission, "candidate_from_spec", lambda *_a, **_kw: pytest.fail("BT reached admission"))
    spec = TaskSpec(url, platform, "single", str(tmp_path / "absent"), options=TaskOptions(media={"selected": True}))
    rows, calls = recorded(monkeypatch, spec)
    assert calls == []
    assert [(row["kind"], row["msg"]) for row in rows if row["t"] == "error"] == [
        ("unsupported", BT_REMOVED_MESSAGE)]
    assert not Path(spec.out_dir).exists()


WORKER_CHILD = r'''
import io,json,pathlib,socket,sys,urllib.request
sys.path.insert(0,sys.argv[1])
from cozone import engines
from cozone.core import worker
from cozone.core.events import Emitter
from cozone.core.models import TaskSpec
spec=TaskSpec.from_json(sys.stdin.readline())
def audit(event,args):
    if event=='socket.connect' and args[1][0]!='127.0.0.1':raise AssertionError('not loopback')
    if event=='socket.getaddrinfo' and str(args[0]) not in ('127.0.0.1','localhost'):
        raise AssertionError('not local DNS')
    if event=='subprocess.Popen':raise AssertionError('unexpected nested process')
sys.addaudithook(audit)
class Recorder:
    def run(self,own,em):
        assert own.platform=='sites' and own.kind=='single'
        assert own.url==spec.url and own.options.media['selected'] is True
        raw=urllib.request.urlopen(own.url,timeout=3).read()
        folder=pathlib.Path(own.out_dir);folder.mkdir()
        (folder/'opaque.bin').write_bytes(raw)
        em.log('recorded explicit media bytes')
worker._find_ffmpeg=lambda _spec:None
engines.get_engine=lambda platform:Recorder() if platform=='sites' else None
buffer=io.StringIO();worker.run_worker(spec,Emitter(buffer))
print(buffer.getvalue(),end='')
'''


def test_real_worker_subprocess_preserves_opaque_signed_http_target(tmp_path):
    body = b"synthetic-media-routing-witness\x00" * 4096
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "audio/mp4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    suffix = "/opaque?token=" + SECRET + "&url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3Dwrong"
    spec = captured(tmp_path, f"http://127.0.0.1:{server.server_port}" + suffix)
    child_root = tmp_path / "child-profile"
    child_root.mkdir()
    environment = dict(os.environ, HTTP_PROXY="", HTTPS_PROXY="", ALL_PROXY="", NO_PROXY="127.0.0.1,localhost")
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        own = child_root / key
        own.mkdir()
        environment[key] = str(own)
    environment["HOMEDRIVE"], environment["HOMEPATH"] = os.path.splitdrive(environment["HOME"])
    try:
        child = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", WORKER_CHILD, str(ROOT)],
            input=spec.to_json() + "\n", capture_output=True, text=True, encoding="utf-8", timeout=20,
            cwd=tmp_path, env=environment)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)
    assert child.returncode == 0, child.stderr
    rows = [event for line in child.stdout.splitlines() if (event := parse_line(line))]
    assert not [row for row in rows if row["t"] == "error"], child.stdout
    assert rows[-1]["t"] == "done" and seen == [suffix]
    assert (Path(spec.out_dir) / "opaque.bin").read_bytes() == body
    assert SECRET not in child.stdout
