"""Real idle waits and cancellation through direct engine/owned HTTP workers.

Only the explicit loopback fixture capability is enabled. No public source,
transport process, payload validation or publication is replaced.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import threading
import time

import pytest

from cozone.core import media_transport as T
from cozone.core.collection_admission import create_collection_spec
from cozone.core.errors import TransientError
from cozone.core.events import Emitter, StopRequested
from cozone.core.media_admission import create_media_spec
from cozone.core.media_discovery import MediaCandidate
from cozone.engines import base
from cozone.engines.media_direct import MediaDirectEngine
from tests.test_v028_collection_admission import pair
from tests.test_v028_ebook_validation import pdf_bytes

DELAY = 3.65  # Greater than the ordinary 3s idle timeout, below the collection 10s limit.


@pytest.fixture
def delayed_files(monkeypatch):
    raw = pdf_bytes()
    arrivals, released, calls, processes = [], threading.Event(), [], []
    blocked = threading.Event()
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            with lock:
                index = 1 + sum(row["path"] == self.path for row in arrivals)
                entry = dict(path=self.path, index=index, arrived=time.monotonic(), headers=dict(self.headers))
                arrivals.append(entry)
            try:
                if (self.path == "/probe-slow.pdf" and index == 1
                        or self.path == "/download-slow.pdf" and index == 2):
                    # Deliberately wait before sending even the response headers.
                    # Windows event waits may return up to a clock tick early.
                    # Enforce the fixture's lower bound instead of weakening the
                    # assertion which proves the ordinary 3s limit was exceeded.
                    while (remaining := DELAY - (time.monotonic() - entry["arrived"])) > 0:
                        if released.wait(remaining):
                            return
                if self.path == "/cancel-probe.pdf":
                    blocked.set()
                    released.wait(20)
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if (self.path == "/cancel.pdf" and index == 2) or self.path == "/deadline.pdf":
                    blocked.set()
                    released.wait(20)
                entry["first_body_at"] = time.monotonic()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    run_owned = T._run_owned
    popen = T.subprocess.Popen

    def track_process(*args, **kwargs):
        process = popen(*args, **kwargs)
        processes.append(process)
        return process

    def fixture_run(request, **kwargs):
        calls.append(dict(operation=request["operation"], io_timeout=request["io_timeout"],
                          remaining=kwargs["deadline"] - time.monotonic()))
        return run_owned(request, allow_loopback=True, **kwargs)

    monkeypatch.setattr(T, "_run_owned", fixture_run)
    monkeypatch.setattr(T.subprocess, "Popen", track_process)
    monkeypatch.setattr(base, "DRY_RUN", False)
    try:
        yield dict(origin=f"http://127.0.0.1:{server.server_port}", raw=raw, arrivals=arrivals,
                   blocked=blocked, released=released, calls=calls, processes=processes)
    finally:
        released.set()
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()


def collection_task(fixture, path, root):
    item, option = pair(kind="ebooks", format="pdf", url=fixture["origin"] + path)
    return create_collection_spec(item, option, str(root), selected=True)


def assert_request_budgets(calls, idle):
    # On Windows, time.monotonic() shares a 15.6ms GetTickCount64 tick across the
    # caller and fixture_run; IEEE-754 binary64 (t + budget) - t can round up by 1 ULP (~3.6e-12s).
    assert [(row["operation"], row["io_timeout"]) for row in calls] == [("probe", idle), ("download", idle)]
    assert 24 <= calls[0]["remaining"] <= 25 + 1e-9
    assert 3599 <= calls[1]["remaining"] <= 3600 + 1e-9


def assert_processes_reaped(fixture):
    assert fixture["processes"]
    for process in fixture["processes"]:
        assert process.returncode is not None
        assert all(stream is None or stream.closed for stream in (process.stdin, process.stdout, process.stderr))
        assert process._handle.closed


@pytest.mark.parametrize("path,slow_index", (("/probe-slow.pdf", 1), ("/download-slow.pdf", 2)))
def test_real_collection_waits_for_first_byte_longer_than_three_seconds(delayed_files, tmp_path, path, slow_index):
    spec = collection_task(delayed_files, path, tmp_path / "selected")
    emitter = Emitter(io.StringIO())
    MediaDirectEngine().run(spec, emitter)
    files = [path for path in (tmp_path / "selected").rglob("*") if path.is_file()]
    assert len(files) == 1 and files[0].suffix == ".pdf" and files[0].read_bytes() == delayed_files["raw"]
    assert emitter.ok == 1 and emitter.fail == emitter.skip == 0
    slow = next(row for row in delayed_files["arrivals"] if row["index"] == slow_index)
    assert slow["first_body_at"] - slow["arrived"] >= DELAY
    assert_request_budgets(delayed_files["calls"], 10.0)
    assert_processes_reaped(delayed_files)
    for row in delayed_files["arrivals"]:
        assert not {"cookie", "authorization", "proxy-authorization"} & {key.lower() for key in row["headers"]}


@pytest.mark.parametrize("path", ("/cancel-probe.pdf", "/cancel.pdf"))
def test_real_collection_cancel_during_ten_second_idle_wait_stays_bounded(delayed_files, tmp_path, path):
    spec = collection_task(delayed_files, path, tmp_path / "cancelled")
    emitter = Emitter(io.StringIO())
    cancelled = []

    def cancel_when_download_is_waiting():
        waiting = delayed_files["blocked"].wait(15)
        cancelled.append((waiting, time.monotonic()))
        emitter.control.put({"op": "stop", "why": "cancel"})

    stopper = threading.Thread(target=cancel_when_download_is_waiting)
    stopper.start()
    try:
        with pytest.raises(StopRequested):
            MediaDirectEngine().run(spec, emitter)
        finished = time.monotonic()
    finally:
        delayed_files["released"].set()
        stopper.join(2)
    assert not stopper.is_alive() and cancelled[0][0]
    assert finished - cancelled[0][1] < 3, "cancel waited for the 10s socket idle timeout"
    assert not [path for path in (tmp_path / "cancelled").rglob("*") if path.is_file()]
    assert emitter.ok == 0
    assert_processes_reaped(delayed_files)


def test_real_ordinary_capture_keeps_existing_three_second_idle_budget(delayed_files, tmp_path):
    candidate = MediaCandidate(delayed_files["origin"] + "/fast.pdf", "document", mime="application/pdf",
                               evidence=("api:owned-delayed-fixture",))
    spec = create_media_spec(candidate, str(tmp_path / "capture"), selected=True)
    emitter = Emitter(io.StringIO())
    MediaDirectEngine().run(spec, emitter)
    files = [path for path in (tmp_path / "capture").rglob("*") if path.is_file()]
    assert len(files) == 1 and files[0].read_bytes() == delayed_files["raw"] and emitter.ok == 1
    assert_request_budgets(delayed_files["calls"], 3.0)
    assert_processes_reaped(delayed_files)


def test_real_ordinary_capture_still_refuses_more_than_three_seconds_idle(delayed_files, tmp_path):
    candidate = MediaCandidate(delayed_files["origin"] + "/probe-slow.pdf", "document", mime="application/pdf",
                               evidence=("api:owned-delayed-fixture",))
    spec = create_media_spec(candidate, str(tmp_path / "capture"), selected=True)
    with pytest.raises(TransientError):
        MediaDirectEngine().run(spec, Emitter(io.StringIO()))
    assert delayed_files["calls"][0]["io_timeout"] == 3.0
    assert not [path for path in (tmp_path / "capture").rglob("*") if path.is_file()]
    assert_processes_reaped(delayed_files)


def test_real_ten_second_idle_does_not_extend_a_short_total_deadline(delayed_files, tmp_path):
    target = tmp_path / "deadline.pdf"
    started = time.monotonic()
    try:
        with pytest.raises(T.MediaTransportError, match="总时限"):
            T.download_to(delayed_files["origin"] + "/deadline.pdf", target, timeout=0.8, io_timeout=10)
        elapsed = time.monotonic() - started
    finally:
        delayed_files["released"].set()
    assert delayed_files["blocked"].is_set()
    assert 0.5 <= elapsed < 3, "a 10s socket idle limit replaced the shorter total deadline"
    assert not list(tmp_path.iterdir())
    assert_processes_reaped(delayed_files)
