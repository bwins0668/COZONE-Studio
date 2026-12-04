"""Worker refresh hook routes owned bytes without changing approved task intent.

The service refresh function is injected here; its closed factories and identity
guards have separate tests. HTTP transport, validation and publication are real.
"""
from __future__ import annotations

from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import threading

import pytest

from cozone.core import media_transport as T
from cozone.core.aggregation_models import CatalogItem, DownloadOption
from cozone.core.collection_admission import create_collection_spec
from cozone.core.errors import UnsupportedError
from cozone.core.events import Emitter
from cozone.core.media_admission import candidate_from_spec, create_media_spec
from cozone.core.media_discovery import MediaCandidate
from cozone.engines import base
from cozone.engines.media_direct import MediaDirectEngine, prepare_output
from tests.test_v028_audio_quality import _wave_bytes


@pytest.fixture
def owned_http(monkeypatch):
    raw = _wave_bytes(rate=48000, channels=1, bits=16, frames=16)
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            seen.append(self.path)
            if self.path != "/fresh.wav?signature=new":
                self.send_error(410)
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    run_owned = T._run_owned
    monkeypatch.setattr(T, "_run_owned", lambda request, **kwargs: run_owned(request, allow_loopback=True, **kwargs))
    monkeypatch.setattr(base, "DRY_RUN", False)
    try:
        yield dict(origin=f"http://127.0.0.1:{server.server_port}", raw=raw, seen=seen)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()


def task(fixture, root):
    item = CatalogItem("netease_music", "123", "music", "Owned recording",
                       source_url="https://music.163.com/song?id=123")
    option = DownloadOption("netease_music", "123", "owned-option",
                            url=fixture["origin"] + "/expired.wav?signature=old",
                            format="wav", mime="audio/wav", availability="public", recording_id="123")
    return create_collection_spec(item, option, str(root), selected=True)


def test_refreshed_candidate_is_used_by_real_transfer_with_same_approved_snapshot(owned_http, tmp_path, monkeypatch):
    from cozone.core import collection_refresh as refresh

    spec = task(owned_http, tmp_path / "selected")
    before = spec.to_json()
    original = candidate_from_spec(spec)
    planned = prepare_output(spec, original)
    calls = []

    def fresh(current, candidate, *, cancel, timeout=25):
        assert current is spec and candidate == original and not cancel() and timeout == 25
        calls.append(candidate)
        return replace(candidate, url=owned_http["origin"] + "/fresh.wav?signature=new")

    monkeypatch.setattr(refresh, "refresh_collection_candidate", fresh)
    emitter = Emitter(io.StringIO())
    MediaDirectEngine().run(spec, emitter)
    assert len(calls) == 1 and spec.to_json() == before
    assert planned.read_bytes() == owned_http["raw"] and emitter.ok == 1
    assert owned_http["seen"] == ["/fresh.wav?signature=new", "/fresh.wav?signature=new"]
    assert [entry for entry in planned.parent.iterdir() if entry.is_file()] == [planned]


@pytest.mark.parametrize("mode", ("dry-run", "existing"))
def test_dry_run_and_existing_file_never_refresh_or_probe(owned_http, tmp_path, monkeypatch, mode):
    from cozone.core import collection_refresh as refresh

    spec = task(owned_http, tmp_path / "selected")
    original = candidate_from_spec(spec)
    if mode == "existing":
        planned = prepare_output(spec, original, create=True)
        planned.write_bytes(owned_http["raw"])
    else:
        spec.options.dry_run = True
    monkeypatch.setattr(refresh, "refresh_collection_candidate", lambda *_a, **_kw: pytest.fail("unexpected refresh"))
    monkeypatch.setattr(T, "probe_media", lambda *_a, **_kw: pytest.fail("unexpected probe"))
    emitter = Emitter(io.StringIO())
    MediaDirectEngine().run(spec, emitter)
    assert not owned_http["seen"]
    if mode == "existing":
        assert emitter.skip == 1 and planned.read_bytes() == owned_http["raw"]
    else:
        assert emitter.ok == 1 and not (tmp_path / "selected").exists()


def test_refresh_refusal_does_not_fall_back_to_expired_approved_url(owned_http, tmp_path, monkeypatch):
    from cozone.core import collection_refresh as refresh

    spec = task(owned_http, tmp_path / "selected")
    before = spec.to_json()

    def refused(*_args, **_kwargs):
        raise UnsupportedError("fresh source no longer offers the approved version")

    monkeypatch.setattr(refresh, "refresh_collection_candidate", refused)
    monkeypatch.setattr(T, "probe_media", lambda *_a, **_kw: pytest.fail("refusal attempted a stale URL"))
    with pytest.raises(UnsupportedError, match="approved version"):
        MediaDirectEngine().run(spec, Emitter(io.StringIO()))
    assert spec.to_json() == before and not owned_http["seen"] and not (tmp_path / "selected").exists()


def test_ordinary_capture_does_not_call_collection_refresh(owned_http, tmp_path, monkeypatch):
    from cozone.core import collection_refresh as refresh

    candidate = MediaCandidate(owned_http["origin"] + "/fresh.wav?signature=new", "audio", mime="audio/wav",
                               evidence=("api:owned-refresh-fixture",))
    spec = create_media_spec(candidate, str(tmp_path / "capture"), selected=True)
    monkeypatch.setattr(refresh, "refresh_collection_candidate", lambda *_a, **_kw: pytest.fail("capture refreshed"))
    emitter = Emitter(io.StringIO())
    MediaDirectEngine().run(spec, emitter)
    files = [entry for entry in (tmp_path / "capture").rglob("*") if entry.is_file()]
    assert emitter.ok == 1 and len(files) == 1 and files[0].read_bytes() == owned_http["raw"]


def test_refresh_cleanup_uncertainty_keeps_ownership_despite_simultaneous_cancel(owned_http, tmp_path, monkeypatch):
    from cozone.core import collection_refresh as refresh

    spec = task(owned_http, tmp_path / "selected")
    emitter = Emitter(io.StringIO())
    ownership = {"provider": object(), "first_cleanup": object(), "second_cleanup": object()}
    failure = T.MediaCleanupError("controlled unresolved source cleanup", ownership=ownership)

    def uncertain(*_args, **_kwargs):
        emitter.control.put({"op": "stop", "why": "cancel"})
        raise failure

    monkeypatch.setattr(refresh, "refresh_collection_candidate", uncertain)
    monkeypatch.setattr(T, "probe_media", lambda *_a, **_kw: pytest.fail("unconfirmed cleanup started transfer"))
    with pytest.raises(UnsupportedError) as caught:
        MediaDirectEngine().run(spec, emitter)
    assert caught.value.cleanup_uncertain is True and caught.value.cleanup_error is failure
    assert caught.value.ownership is ownership and caught.value.__cause__ is failure
    assert emitter.control.stopped and not owned_http["seen"] and not (tmp_path / "selected").exists()
