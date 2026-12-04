"""Typed containment survives real session/provider/controller/refresh boundaries.

The transport boundary raises a controlled typed error. No process is leaked,
no global transport latch is set, and no public network or account is used.
"""
from __future__ import annotations

import base64
import io
import json
import time
from types import SimpleNamespace

import pytest

from cozone.core import collection_refresh as R
from cozone.core import media_transport as T
from cozone.core import public_source_session as S
from cozone.core.aggregation_models import CatalogItem, DownloadOption
from cozone.core.audio_quality import AudioQuality
from cozone.core.bilibili_music_provider import BilibiliMusicProvider
from cozone.core.collection_admission import create_collection_spec
from cozone.core.errors import ErrorKind, UnsupportedError
from cozone.core.events import Emitter
from cozone.core.media_admission import candidate_from_spec
from cozone.core.netease_music_provider import NetEaseMusicProvider
from cozone.engines import base
from cozone.engines.media_direct import MediaDirectEngine
from tests.test_v0281_bilibili_music_provider import BVID, SOURCE, fixtures


def controlled_cleanup():
    ownership = {"controlled_owner": object(), "operation_error": object(), "stage": "fixture-only-stage"}
    cause = RuntimeError("controlled original cleanup cause")
    error = T.MediaCleanupError("controlled unconfirmed transport cleanup", ownership=ownership)
    error.__cause__ = cause
    return error, ownership, cause


@pytest.mark.parametrize("session_type,params", [(S.BiliGuestSession, {"keyword": "fixture music"}),
                                                (S.NetEasePublicSession, {"s": "fixture music"})])
def test_session_keeps_exact_uncertain_cleanup_owner_and_cause(monkeypatch, session_type, params):
    error, ownership, cause = controlled_cleanup()
    calls = []

    def unresolved(request, **_kwargs):
        calls.append(request["public_session"]["endpoint"])
        raise error

    monkeypatch.setattr(T, "_run_owned", unresolved)
    session = session_type()
    with pytest.raises(T.MediaCleanupError) as caught:
        session.fetch("search", params)
    assert caught.value is error and caught.value.ownership is ownership and caught.value.__cause__ is cause
    assert caught.value.cleanup_uncertain is True and len(calls) == 1
    if isinstance(session, S.BiliGuestSession):
        assert session._state == [] and session._lock.acquire(blocking=False)
        session._lock.release()


@pytest.mark.parametrize("session_type,params", [(S.BiliGuestSession, {"keyword": "fixture music"}),
                                                (S.NetEasePublicSession, {"s": "fixture music"})])
@pytest.mark.parametrize("cancelled", [False, True])
def test_ordinary_safe_network_wrap_and_original_cancellation_are_unchanged(
        monkeypatch, session_type, params, cancelled):
    error = T.MediaCancelled("媒体请求已取消") if cancelled else T.MediaTransportError("媒体返回HTTP 503")

    def failure(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(T, "_run_owned", failure)
    expected = T.MediaCancelled if cancelled else S.PublicSourceSessionError
    with pytest.raises(expected) as caught:
        session_type().fetch("search", params)
    if cancelled:
        assert caught.value is error
    else:
        assert caught.value is not error and caught.value.__cause__ is error and str(caught.value) == "媒体返回HTTP 503"
        assert not getattr(caught.value, "cleanup_uncertain", False)


def partial_bili(monkeypatch, failure):
    data = fixtures()
    data["view"]["pages"].append({"cid": 99, "part": "第二段", "duration": 53})
    calls = []

    def exchange(request, **_kwargs):
        policy = request["public_session"]
        endpoint, params = policy["endpoint"], policy["params"]
        calls.append((endpoint, dict(params)))
        if endpoint == "playurl" and params["cid"] == 99:
            raise failure
        state, status = policy["state"], 200
        if endpoint == "home":
            body, status = b"home", 302
        elif endpoint == "fingerprint":
            body = b'{"code":0,"data":{"b_3":"fixture_three","b_4":"fixture_four"}}'
            state = [{"name": name, "value": "fixture_value", "domain": "bilibili.com", "host_only": False,
                      "expires": time.time() + 60} for name in ("buvid3", "buvid4")]
        else:
            body = json.dumps({"code": 0, "data": data[endpoint]}).encode()
        return {"operation": "metadata", "url": request["url"], "body": base64.b64encode(body).decode("ascii"),
                "content_type": "application/json", "status": status, "headers": {}, "body_truncated": False,
                "total_bytes": len(body), "public_session_state": state}

    monkeypatch.setattr(T, "_run_owned", exchange)
    provider = BilibiliMusicProvider(probe=lambda *_a, **_kw: SimpleNamespace(
        status=200, prefix=b"\0\0\0\x18ftypisom", total_bytes=1234))
    item = CatalogItem(provider.info.id, BVID, "music", "Owned partial fixture", source_url=SOURCE)
    return provider, item, calls


def test_bili_partial_detail_cannot_downgrade_cleanup_after_a_valid_first_part(monkeypatch):
    error, ownership, cause = controlled_cleanup()
    provider, item, calls = partial_bili(monkeypatch, error)
    with pytest.raises(T.MediaCleanupError) as caught:
        provider.detail(item)
    assert caught.value is error and caught.value.ownership is ownership and caught.value.__cause__ is cause
    assert [params["cid"] for endpoint, params in calls if endpoint == "playurl"] == [42, 99]
    assert provider._client._lock.acquire(blocking=False)
    provider._client._lock.release()
    provider.close()


def test_controller_retains_session_cleanup_and_does_not_reopen_capacity_after_thread_ends(monkeypatch, request):
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication
    from cozone.gui import aggregation_controller as C
    from tests import qt_helpers

    qt_helpers.qapp(request)
    monkeypatch.setattr(C, "_CONTAINMENT_FAILURES", [])
    error, ownership, cause = controlled_cleanup()
    provider, item, calls = partial_bili(monkeypatch, error)
    registry = SimpleNamespace(providers=lambda: (provider,))
    controller = C.AggregationController("music", registry=registry, max_workers=1)
    failed, results = [], []
    controller.failed.connect(lambda *args: failed.append(args))
    controller.detail_finished.connect(lambda *args: results.append(args))
    try:
        controller.detail(item)
        deadline = time.monotonic() + 4
        while controller.busy and time.monotonic() < deadline:
            QApplication.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            time.sleep(.003)
        assert not controller.busy and controller.physical_active_count == 0
        assert results == [] and len(failed) == 1 and "清理" in failed[0][-1]
        assert controller._life.containment_fault is True and C._CONTAINMENT_FAILURES == [error]
        assert error.ownership is ownership and error.__cause__ is cause
        before = len(calls)
        with pytest.raises(RuntimeError, match="清理"):
            controller.search("must remain contained")
        assert len(calls) == before
    finally:
        controller.close()
        controller.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        provider.close()


@pytest.mark.parametrize("surface", ["refresh", "engine"])
def test_real_netease_session_cleanup_reaches_refresh_and_nonretryable_engine_without_old_url(
        monkeypatch, tmp_path, surface):
    error, ownership, cause = controlled_cleanup()

    def unresolved(*_a, **_kw):
        raise error

    monkeypatch.setattr(T, "_run_owned", unresolved)
    monkeypatch.setattr(R, "_create_provider", lambda _identifier: NetEaseMusicProvider())
    monkeypatch.setattr(T, "probe_media", lambda *_a, **_kw: pytest.fail("cleanup attempted an old payload URL"))
    monkeypatch.setattr(T, "download_to", lambda *_a, **_kw: pytest.fail("cleanup attempted a transfer"))
    monkeypatch.setattr(base, "DRY_RUN", False)
    item = CatalogItem("netease_music", "123", "music", "Owned fixture", source_url="https://music.163.com/song?id=123")
    option = DownloadOption("netease_music", "123", "mp3-128000", url="https://cdn.example.test/expired.mp3",
                            format="mp3", mime="audio/mpeg", quality=AudioQuality(codec="mp3", container="mp3",
                            lossless=False, bitrate=128000), availability="public", source_url=item.source_url,
                            recording_id="123")
    root = tmp_path / "never-published"
    spec = create_collection_spec(item, option, str(root), selected=True)
    approved = spec.to_json()
    if surface == "refresh":
        with pytest.raises(T.MediaCleanupError) as caught:
            R.refresh_collection_candidate(spec, candidate_from_spec(spec))
        assert caught.value is error and caught.value.ownership is ownership and caught.value.__cause__ is cause
    else:
        with pytest.raises(UnsupportedError) as caught:
            MediaDirectEngine().run(spec, Emitter(io.StringIO()))
        assert caught.value.kind is ErrorKind.UNSUPPORTED and caught.value.cleanup_uncertain is True
        assert caught.value.cleanup_error is error and caught.value.ownership is ownership
        assert caught.value.__cause__ is error and error.__cause__ is cause
    assert spec.to_json() == approved and not root.exists()
