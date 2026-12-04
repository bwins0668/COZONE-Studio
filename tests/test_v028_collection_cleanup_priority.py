"""Real direct/transport cleanup coupling with a controlled, process-free producer.

Only HTTP probing/body acquisition and the validator fault are injected. The
transport creates, identifies, checks and either publishes or retains its own
staging file. No native process is made orphaned to exercise uncertainty.
"""
from __future__ import annotations

import hashlib
import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from cozone.core import collection_validation as V, media_transport as T
from cozone.core.aggregation_models import CatalogItem, DownloadOption
from cozone.core.audio_quality import AudioQuality
from cozone.core.collection_admission import create_collection_spec
from cozone.core.errors import UnsupportedError
from cozone.core.events import Emitter, StopRequested
from cozone.engines import base
from cozone.engines.media_direct import MediaDirectEngine
from tests.test_v028_audio_quality import _wave_bytes


@pytest.fixture
def coupled(tmp_path, monkeypatch):
    raw = _wave_bytes(rate=48000, channels=1, bits=24, frames=8)
    url = "https://owned.example.invalid/audio.wav"
    item = CatalogItem("fixture", "recording", "music", "Owned fixture")
    option = DownloadOption("fixture", "recording", "wav24", url=url, format="wav", mime="audio/wav",
                            quality=AudioQuality(lossless=True), availability="public")
    spec = create_collection_spec(item, option, str(tmp_path / "selected"), selected=True, lossless_only=True)
    emitter = Emitter(io.StringIO())
    stages, boundaries = [], []
    original_download = T.download_to
    monkeypatch.setattr(base, "DRY_RUN", False)
    monkeypatch.setattr(T, "probe_media", lambda *_a, **_kw: T.ResponseInfo(url, "audio/wav", len(raw), 200, {}, raw))

    def produce(request, **_kwargs):
        assert request["operation"] == "download"
        path = Path(request["temp"])
        initial = path.stat()
        assert (initial.st_dev, initial.st_ino) == (request["temp_dev"], request["temp_ino"])
        path.write_bytes(raw)
        stages.append(path)
        return dict(url=url, bytes_written=len(raw), content_type="audio/wav", total_bytes=len(raw),
                    sha256=hashlib.sha256(raw).hexdigest())

    def observe_download(*args, **kwargs):
        try:
            return original_download(*args, **kwargs)
        except BaseException as error:
            boundaries.append(error)
            raise

    monkeypatch.setattr(T, "_run_owned", produce)
    monkeypatch.setattr(T, "download_to", observe_download)
    return SimpleNamespace(raw=raw, spec=spec, emitter=emitter, stages=stages, boundaries=boundaries,
                           root=tmp_path / "selected")


def capture_failure(coupled):
    try:
        MediaDirectEngine().run(coupled.spec, coupled.emitter)
    except BaseException as error:
        return error
    pytest.fail("the controlled validator fault was swallowed")


def test_cancel_cannot_replace_uncertain_cleanup_before_transport_finally(coupled, monkeypatch):
    original = []
    owner = object()  # An identity sentinel, not a real or unowned process.

    def unknown_cleanup(path, *_args, **_kwargs):
        identity = path.stat()
        error = T.MediaCleanupError("synthetic unresolved decoder", ownership=dict(
            process=owner, temporary=path, temp_identity=(identity.st_dev, identity.st_ino),
            process_reaped=False, control_handle_retained=True))
        original.append(error)
        coupled.emitter.control.put({"op": "stop", "why": "cancel"})
        raise error

    monkeypatch.setattr(V, "validate_collection_file", unknown_cleanup)
    caught = capture_failure(coupled)
    assert len(coupled.stages) == len(coupled.boundaries) == len(original) == 1
    assert coupled.boundaries[0] is original[0], "cleanup ownership was replaced by the stop signal"
    stage = coupled.stages[0]
    assert stage.is_file() and stage.read_bytes() == coupled.raw
    assert isinstance(caught, UnsupportedError), "existing non-retryable cleanup classification must be retained"
    assert caught.cleanup_uncertain is True and caught.ownership is original[0].ownership
    assert caught.cleanup_error is original[0] and caught.ownership["process"] is owner
    assert caught.ownership["temporary"] == stage
    assert caught.ownership["temp_identity"] == (stage.stat().st_dev, stage.stat().st_ino)
    assert [path for path in coupled.root.rglob("*") if path.is_file()] == [stage]
    assert coupled.emitter.ok == coupled.emitter.skip == coupled.emitter.fail == 0


@pytest.mark.parametrize("mode", ["ordinary_error", "ordinary_cancel", "successful_cancel", "interrupt", "system_exit"])
def test_normal_failures_cancel_and_base_exceptions_clean_only_their_stage(coupled, monkeypatch, mode):
    original = UnsupportedError("synthetic regular refusal")
    if mode == "interrupt":
        original = KeyboardInterrupt("synthetic interrupt")
    elif mode == "system_exit":
        original = SystemExit("synthetic exit")

    def validate(_path, *_args, **_kwargs):
        if mode != "ordinary_error":
            coupled.emitter.control.put({"op": "stop", "why": "cancel"})
        if mode != "successful_cancel":
            raise original

    monkeypatch.setattr(V, "validate_collection_file", validate)
    caught = capture_failure(coupled)
    assert len(coupled.stages) == len(coupled.boundaries) == 1
    if mode in ("ordinary_cancel", "successful_cancel"):
        assert isinstance(caught, StopRequested) and caught is coupled.boundaries[0]
    else:
        assert caught is original and coupled.boundaries[0] is original
    assert not getattr(caught, "cleanup_uncertain", False)
    assert not coupled.stages[0].exists()
    assert not [path for path in coupled.root.rglob("*") if path.is_file()]
    assert coupled.emitter.ok == coupled.emitter.skip == coupled.emitter.fail == 0


def test_success_still_reaches_original_exclusive_publication(coupled, monkeypatch):
    monkeypatch.setattr(V, "validate_collection_file", lambda *_a, **_kw: None)
    MediaDirectEngine().run(coupled.spec, coupled.emitter)
    assert len(coupled.stages) == 1 and not coupled.boundaries
    assert not coupled.stages[0].exists()
    files = [path for path in coupled.root.rglob("*") if path.is_file()]
    assert len(files) == 1 and files[0].read_bytes() == coupled.raw
    assert files[0].suffix == ".wav" and coupled.emitter.ok == 1
