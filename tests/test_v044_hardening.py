"""v0.44 audit hardening regressions (offline, no real network / QtWebEngine).

* media_streams: a 0-byte leftover of an interrupted save is unlinked and the download goes on
  (``download_stream`` refuses an existing target); a non-empty file still skips as 「已存在」
* media_streams: junk task options (min_free_mb / speed_limit_kb / timeout) convert defensively
  (``_option_int`` / ``_option_float``, like media_direct._integer) instead of crashing the run
* updater._download: a stream over the declared size or the 2 GiB hard cap aborts early (fake session)
* updater._write_record: goes through core.durable.atomic_write_text (monkeypatched spy) and fsyncs
* ytdl_runner.TRANSIENT_RE: the bare codes 412 / -352 / 352) / -401 need word boundaries
* ytdl_runner: OG_YTDL_FORMAT is ignored in a frozen build; concurrent_fragment_downloads defaults to 4;
  the retry backoff sleeps in 0.5 s slices and honours a stop control line / a local error at once
* trash._append_names: fsync after the append
* login_dialog: _shutdown disconnects cookieAdded / cookieRemoved; _toggle releases its dialog (deleteLater)
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from cozone.core import trash
from cozone.core import updater as u
from cozone.core.errors import DiskFullError
from cozone.core.events import Emitter, StopRequested
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import media_streams as M
from cozone.engines import ytdl_runner as YR


# ====================================================================== helpers
class _Em:
    """Minimal emitter stand-in for the runner: records events, no control (the in-process caller path)."""

    def __init__(self):
        self.files: list[tuple] = []
        self.logs: list[tuple] = []
        self.local_error = None
        self.ok = self.skip = self.fail = 0

    def log(self, msg, level="info"):
        self.logs.append((level, str(msg)))

    def warn(self, msg):
        self.log(msg, "warn")

    def add_total(self, n=1):
        pass

    def file(self, status, path, msg="", **kwargs):
        self.files.append((status, str(path), msg))

    def bytes(self, *a, **k):
        pass


def _spec(out: Path, **opts) -> TaskSpec:
    o = dict(sleep=0, timeout=5, file_workers=1)
    o.update(opts)
    return TaskSpec(url="https://www.bilibili.com/video/BV1", platform="bilibili", kind="single",
                    out_dir=str(out), options=TaskOptions(**o))


def _runner(out: Path, em=None, **opts) -> YR.YtdlRunner:
    return YR.YtdlRunner(_spec(out, **opts), em if em is not None else _Em(), str(out / "%(id)s.%(ext)s"))


ORIGIN = "https://media.example.test/path/index.m3u8"


def _stream_spec(out: Path) -> TaskSpec:
    from cozone.core.media_admission import create_media_spec
    from cozone.core.media_discovery import MediaCandidate

    selected = MediaCandidate(ORIGIN, "hls", title="v044 fixture", evidence=("hls-manifest",))
    return create_media_spec(selected, out, selected=True, ffmpeg=None)


def _fake_stream_download(monkeypatch, calls):
    def fake(candidate, target, **kwargs):
        calls.append((Path(target), kwargs))
        assert not Path(target).exists(), "download_stream refuses an existing target (FileExistsError)"
        Path(target).write_bytes(b"media")
        return M.StreamDownloadResult(Path(target), 5, 5, 1, "hls")

    monkeypatch.setattr(M, "download_stream", fake)


# ====================================================================== ytdl_runner: fragment concurrency
@pytest.mark.parametrize("workers,want", [(None, 4), (0, 4), (2, 2), (7, 7), (-3, 1)])
def test_concurrent_fragment_downloads_defaults_to_four(og_tmp, workers, want):
    yr = _runner(og_tmp, file_workers=workers)
    assert yr.ydl.params["concurrent_fragment_downloads"] == want, workers
    yr.close()


# ====================================================================== ytdl_runner: TRANSIENT_RE word boundaries
@pytest.mark.parametrize("text", [
    "HTTP Error 412: Precondition Failed", "(-352)", "error -352", "code 352)", "-401",
    "风控校验失败", "Connection reset by peer", "HTTP Error 503", "Read timed out", "try later",
])
def test_transient_re_still_matches_real_codes(text):
    assert YR.TRANSIENT_RE.search(text), text


@pytest.mark.parametrize("text", [
    "BV1412x", "14120", "4120", "id 13520", "x-3520", "1-352", "-4013", "94012", "20260412",
])
def test_transient_re_ignores_codes_inside_longer_numbers(text):
    assert not YR.TRANSIENT_RE.search(text), text


# ====================================================================== ytdl_runner: OG_YTDL_FORMAT frozen guard
def test_og_ytdl_format_applies_only_when_not_frozen(og_tmp, monkeypatch):
    monkeypatch.setenv("OG_YTDL_FORMAT", "worst")
    spec = _spec(og_tmp, max_height=720)
    yr = YR.YtdlRunner(spec, _Em(), str(og_tmp / "%(id)s.%(ext)s"))
    assert yr.ydl.params.get("format") == "worst"
    assert "format_sort" not in yr.ydl.params
    yr.close()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    yr = YR.YtdlRunner(spec, _Em(), str(og_tmp / "%(id)s.%(ext)s"))
    assert yr.ydl.params.get("format") != "worst", "a frozen build must ignore the environment knob"
    assert yr.ydl.params.get("format_sort") == ["res:720"], "the height cap's format_sort stays"
    yr.close()


# ====================================================================== ytdl_runner: sliced retry backoff
def test_retry_wait_sleeps_in_half_second_slices(og_tmp, monkeypatch):
    yr = _runner(og_tmp)
    sleeps: list[float] = []
    monkeypatch.setattr(YR.time, "sleep", sleeps.append)
    yr._retry_wait(1.2)
    assert sleeps == [pytest.approx(0.5), pytest.approx(0.5), pytest.approx(0.2)]
    yr.close()


def test_retry_wait_stops_at_once_on_local_error(og_tmp, monkeypatch):
    em = _Em()
    yr = _runner(og_tmp, em)
    sleeps: list[float] = []
    monkeypatch.setattr(YR.time, "sleep", sleeps.append)
    em.local_error = DiskFullError("磁盘已满", local="disk")
    with pytest.raises(DiskFullError):
        yr._retry_wait(12.0)
    assert sleeps == [], "a local error must not wait out the backoff"
    yr.close()


def test_retry_wait_interrupted_by_stop_control(og_tmp):
    em = Emitter(io.StringIO())
    yr = _runner(og_tmp, em)
    em.control.put({"op": "stop", "why": "cancel"})
    start = time.monotonic()
    with pytest.raises(StopRequested):
        yr._retry_wait(12.0)
    assert time.monotonic() - start < 1.0
    yr.close()


def test_retry_wait_notices_a_stop_arriving_mid_wait(og_tmp):
    em = Emitter(io.StringIO())
    yr = _runner(og_tmp, em)
    timer = threading.Timer(0.1, lambda: em.control.put({"op": "stop", "why": "pause"}))
    timer.start()
    start = time.monotonic()
    with pytest.raises(StopRequested):
        yr._retry_wait(12.0)
    elapsed = time.monotonic() - start
    assert elapsed < 1.5, f"the stop was only noticed after {elapsed:.2f} s"
    timer.join(5)
    yr.close()


def test_download_retry_uses_the_sliced_wait(og_tmp, monkeypatch):
    yr = _runner(og_tmp)

    class FakeYdl:
        calls = 0

        def extract_info(self, url, download=True):
            self.calls += 1
            if self.calls == 1:
                raise OSError("HTTP Error 503: Service Unavailable")
            return {"id": "BV1"}

    yr.ydl = FakeYdl()
    waits: list[float] = []
    monkeypatch.setattr(yr, "_retry_wait", waits.append)
    assert yr.download("https://www.bilibili.com/video/BV1", retries=1) is True
    assert waits == [6.0], "the 6 s backoff goes through the sliced waiter"
    yr.close()


# ====================================================================== media_streams: 0-byte leftover / junk options
def test_zero_byte_leftover_is_unlinked_and_download_continues(og_tmp, monkeypatch):
    from cozone.core.media_admission import candidate_from_spec
    from cozone.engines import bandwidth_runtime
    from cozone.engines.media_direct import prepare_output

    spec = _stream_spec(og_tmp)
    cand = candidate_from_spec(spec, allow_streams=True)
    path = prepare_output(spec, cand, create=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")                                   # the interrupted save's 0-byte leftover
    calls: list = []
    _fake_stream_download(monkeypatch, calls)
    monkeypatch.setattr(bandwidth_runtime, "active_budget", lambda: None)
    em = Emitter(io.StringIO())
    M.MediaStreamsEngine().run(spec, em)
    assert em.ok == 1 and em.fail == 0 and em.skip == 0
    assert len(calls) == 1
    assert os.path.normcase(str(calls[0][0])) == os.path.normcase(str(path.resolve()))


def test_nonempty_existing_file_is_still_skipped(og_tmp, monkeypatch):
    from cozone.core.media_admission import candidate_from_spec
    from cozone.engines.media_direct import prepare_output

    spec = _stream_spec(og_tmp)
    cand = candidate_from_spec(spec, allow_streams=True)
    path = prepare_output(spec, cand, create=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"owned existing bytes")
    calls: list = []
    _fake_stream_download(monkeypatch, calls)
    em = Emitter(io.StringIO())
    M.MediaStreamsEngine().run(spec, em)
    assert em.skip == 1 and calls == [], "a real file is never downloaded over"
    assert path.read_bytes() == b"owned existing bytes"


def test_junk_options_convert_defensively_in_run(og_tmp, monkeypatch):
    from cozone.engines import bandwidth_runtime

    spec = _stream_spec(og_tmp)
    spec.options.min_free_mb = "not-a-number"
    spec.options.speed_limit_kb = None
    spec.options.timeout = "abc"
    calls: list = []
    _fake_stream_download(monkeypatch, calls)
    monkeypatch.setattr(bandwidth_runtime, "active_budget", lambda: None)
    em = Emitter(io.StringIO())
    M.MediaStreamsEngine().run(spec, em)                    # before: int()/float() raised here
    assert em.ok == 1 and em.fail == 0
    assert calls[0][1]["timeout"] == 3600, "junk timeout falls back to the 3600 s floor"


@pytest.mark.parametrize("value,want", [
    (None, 0), ("junk", 0), (True, 0), (False, 0), (-5, 0), ("12", 12), (3.9, 3), (7, 7),
])
def test_option_int(value, want):
    assert M._option_int(value) == want


def test_option_int_default_and_non_finite():
    assert M._option_int(None, 9) == 9
    assert M._option_int(float("nan")) == 0
    assert M._option_int(float("inf")) == 0


@pytest.mark.parametrize("value,want", [
    (None, 0.0), ("junk", 0.0), (True, 0.0), ("2.5", 2.5), (3, 3.0), (-1.5, -1.5),
])
def test_option_float(value, want):
    assert M._option_float(value) == want


def test_option_float_non_finite_falls_back():
    assert M._option_float(float("nan"), 3600.0) == 3600.0
    assert M._option_float(float("inf"), 3600.0) == 3600.0
    assert M._option_float("1e999", 5.0) == 5.0


# ====================================================================== updater: early size cap (fake stream)
class _FakeResponse:
    def __init__(self, chunks, headers=None):
        self.chunks = list(chunks)
        self.headers = headers or {}
        self.served = 0

    def raise_for_status(self):
        pass

    def iter_content(self, size):
        for chunk in self.chunks:
            self.served += 1
            yield chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, response):
        self.response = response

    def get(self, url, **kwargs):
        return self.response

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _wheel(size: int) -> dict:
    # a non-PYPI_FILES url: _candidate_urls yields exactly one candidate -> one deterministic attempt
    return {"filename": "og_fakepkg-2.0.0-py3-none-any.whl",
            "url": "https://files.example.test/og_fakepkg-2.0.0-py3-none-any.whl",
            "sha256": "0" * 64, "size": size}


def _run_download(monkeypatch, folder: Path, wheel: dict, response: _FakeResponse) -> Path:
    monkeypatch.setattr(u, "_proxies", lambda: None)
    monkeypatch.setattr(u, "_session", lambda: _FakeSession(response))
    dest = folder / wheel["filename"]
    u._download(wheel, u.SOURCES[0], dest, lambda pct, msg: None, 0, 100)
    return dest


def test_download_hard_cap_is_two_gib():
    assert u.MAX_WHEEL_BYTES == 2 * 1024**3


def test_download_aborts_when_stream_passes_declared_size(og_tmp, monkeypatch):
    resp = _FakeResponse([b"x" * 64] + [b"y" * 64] * 40)
    with pytest.raises(ConnectionError, match="上限"):
        _run_download(monkeypatch, og_tmp, _wheel(10), resp)
    assert resp.served == 1, "must abort on the first oversized chunk, not drain the stream"
    assert not (og_tmp / "og_fakepkg-2.0.0-py3-none-any.whl").exists(), "the partial file is removed"


def test_download_aborts_over_hard_cap_without_declared_size(og_tmp, monkeypatch):
    monkeypatch.setattr(u, "MAX_WHEEL_BYTES", 128)
    resp = _FakeResponse([b"x" * 100, b"y" * 100] + [b"z" * 100] * 40)
    with pytest.raises(ConnectionError, match="上限"):
        _run_download(monkeypatch, og_tmp, _wheel(0), resp)
    assert resp.served == 2, "the first 100-byte chunk fits the 128 cap; the second passes it and aborts"
    assert not (og_tmp / "og_fakepkg-2.0.0-py3-none-any.whl").exists()


def test_download_refuses_oversized_content_length_before_any_byte(og_tmp, monkeypatch):
    monkeypatch.setattr(u, "MAX_WHEEL_BYTES", 128)
    resp = _FakeResponse([b"x" * 10], headers={"Content-Length": "1000"})
    with pytest.raises(ConnectionError, match="上限"):
        _run_download(monkeypatch, og_tmp, _wheel(0), resp)
    assert resp.served == 0, "a declared oversized body is refused before the first chunk"


def test_download_declared_size_over_hard_cap_is_refused(og_tmp, monkeypatch):
    monkeypatch.setattr(u, "MAX_WHEEL_BYTES", 128)
    resp = _FakeResponse([b"x" * 10])
    with pytest.raises(ConnectionError, match="上限"):
        _run_download(monkeypatch, og_tmp, _wheel(1000), resp)
    assert resp.served == 0


def test_download_matching_size_and_digest_still_works(og_tmp, monkeypatch):
    data = b"wheel bytes" * 100
    wheel = _wheel(len(data))
    wheel["sha256"] = hashlib.sha256(data).hexdigest()
    resp = _FakeResponse([data[:500], data[500:]])
    dest = _run_download(monkeypatch, og_tmp, wheel, resp)
    assert dest.read_bytes() == data


# ====================================================================== updater: durable record write
def test_write_record_goes_through_durable(monkeypatch, fresh_appdata):
    calls = []
    real = u.atomic_write_text

    def spy(path, text, **kwargs):
        calls.append((Path(path), text, kwargs))
        return real(path, text, **kwargs)

    monkeypatch.setattr(u, "atomic_write_text", spy)
    rec = {"gallery_dl": {"version": "1.32.19", "dir": "gallery_dl-1.32.19", "status": "ok", "previous": None}}
    u._write_record(rec)
    assert len(calls) == 1, "_write_record must delegate to core.durable.atomic_write_text"
    path, text, _ = calls[0]
    assert path == u._record_path()
    assert json.loads(text) == rec
    assert json.loads(u._record_path().read_text("utf-8")) == rec
    assert not list(u.extractors_dir().glob("*.tmp")), "no stray temp file of the old manual write"


def test_write_record_fsyncs_the_record(monkeypatch, fresh_appdata):
    from cozone.core import durable

    synced = []
    real_sync = durable._sync

    def spy(fd):
        synced.append(fd)
        return real_sync(fd)

    monkeypatch.setattr(durable, "_sync", spy)
    u._write_record({"yt_dlp": {"version": "2026.11.1", "dir": "yt_dlp-2026.11.1", "status": "ok"}})
    assert synced, "the record write must fsync before the replace"
    assert u._read_record()["yt_dlp"]["version"] == "2026.11.1"


# ====================================================================== trash: fsync after append
def test_append_names_fsyncs_after_append(og_tmp, monkeypatch):
    folder = og_tmp / "folder"
    folder.mkdir()
    synced = []
    real_fsync = os.fsync

    def spy(fd):
        synced.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(trash.os, "fsync", spy)
    added = trash._append_names(str(folder), ["a.mp4", "b.mp4"], "2026-11-18 22:00", frozenset())
    assert added == 2 and len(synced) == 1
    text = (folder / ".og_deleted.txt").read_text("utf-8")
    assert "a.mp4\t2026-11-18 22:00\n" in text and "b.mp4\t2026-11-18 22:00\n" in text
    synced.clear()
    assert trash._append_names(str(folder), ["a.mp4", "c.mp4"], "2026-11-18 22:05", frozenset({"a.mp4"})) == 1
    assert len(synced) == 1, "every real append fsyncs; a duplicate-only append writes nothing"
    synced.clear()
    assert trash._append_names(str(folder), ["a.mp4"], "2026-11-18 22:10", frozenset({"a.mp4"})) == 0
    assert synced == []


def test_record_deleted_appends_durably(og_tmp, monkeypatch):
    folder = og_tmp / "f2"
    folder.mkdir()
    synced = []
    real_fsync = os.fsync

    def spy(fd):
        synced.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(trash.os, "fsync", spy)
    assert trash.record_deleted([str(folder / "x.mp4"), str(folder / "y.mp4")]) == 2
    assert synced
    assert "x.mp4" in (folder / ".og_deleted.txt").read_text("utf-8")


# ====================================================================== login_dialog: lifetime (no QtWebEngine)
def test_shutdown_disconnects_cookie_signals():
    from cozone.gui import login_dialog as ld

    class Sig:
        def __init__(self):
            self.disconnected = []

        def disconnect(self, fn):
            self.disconnected.append(fn)

    class Store:
        def __init__(self):
            self.cookieAdded, self.cookieRemoved = Sig(), Sig()

    class Profile:
        def __init__(self):
            self.store = Store()

        def cookieStore(self):
            return self.store

    class Timer:
        def __init__(self):
            self.stopped = False

        def stop(self):
            self.stopped = True

    browser = ld.WebLoginBrowser.__new__(ld.WebLoginBrowser)   # no QtWebEngine needed for the lifetime logic
    browser._closed = False
    browser._timer = Timer()
    browser.profile = Profile()
    browser._added = lambda c: None
    browser._removed = lambda c: None
    browser._shutdown()
    assert browser._closed and browser._timer.stopped
    assert browser.profile.store.cookieAdded.disconnected == [browser._added]
    assert browser.profile.store.cookieRemoved.disconnected == [browser._removed]
    browser._shutdown()                                        # idempotent: no second disconnect
    assert len(browser.profile.store.cookieAdded.disconnected) == 1


def test_toggle_releases_the_login_dialog(monkeypatch):
    from cozone.gui import login_dialog as ld

    made = []

    class FakeDialog:
        def __init__(self, platform, parent, settings):
            made.append(self)
            self.deleted = False

        def exec(self):
            return 0

        def deleteLater(self):
            self.deleted = True

    monkeypatch.setattr(ld, "is_logged_in", lambda p: False)
    monkeypatch.setattr(ld, "LoginBrowser", FakeDialog)
    manager = SimpleNamespace(s=None, refresh=lambda: None)
    ld.LoginManager._toggle(manager, "bilibili")
    assert len(made) == 1 and made[0].deleted is True, "_toggle must deleteLater like _relogin"
