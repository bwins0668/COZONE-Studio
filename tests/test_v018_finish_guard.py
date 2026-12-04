"""Bookkeeping failure and dead worker threads cannot strand running task slots."""
from __future__ import annotations

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec


def test_finish_error_is_logged_retried_once_and_releases_the_process(monkeypatch, og_tmp):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    s = S.Scheduler(lambda: (2, {}), lambda st: None)
    st = s.add(TaskSpec(url="https://x.com/a/status/1", platform="x", kind="single", out_dir=str(og_tmp)))
    st.status = S.RUNNING
    monkeypatch.setattr(s, "_net_down", lambda *a: (_ for _ in ()).throw(RuntimeError("fault in finish")))
    s._finish_guard(st, [], False)
    assert st.status == S.QUEUED and st.proc is None and st.retries == 1
    assert "内部错误" in st.message and "fault in finish" in st.message
    st.status = S.RUNNING
    s._finish_guard(st, [], False)
    assert st.status == S.FAILED and st.retries == 1
    s.shutdown()


def test_ended_thread_is_recovered_after_ten_seconds(monkeypatch, og_tmp):
    monkeypatch.setattr(S.Scheduler, "_loop", lambda self: None)
    s = S.Scheduler(lambda: (2, {}), lambda st: None, auto_retry=lambda: 0)
    st = s.add(TaskSpec(url="https://x.com/a/status/1", platform="x", kind="single", out_dir=str(og_tmp)))
    st.status = S.RUNNING
    s._worker_threads[st.id] = type("Ended", (), {"is_alive": lambda self: False})()
    s._sweep_finished_threads(100.0)
    assert st.status == S.RUNNING
    s._sweep_finished_threads(111.0)
    assert st.status == S.FAILED and st.error_reason == "process_lost" and st.proc is None
    s.shutdown()
