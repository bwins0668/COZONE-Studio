"""Captured-media diagnostics redact signed URLs without changing executable task data."""
from __future__ import annotations

import logging
import json

import pytest

from cozone.core import scheduler as S, task_state as TS
from cozone.core.media_discovery import redact_url
from cozone.core.models import TaskOptions, TaskSpec


URLS = (
    ("https://cdn.example.test/audio.m4a?signature=PrivateQuerySignature", "PrivateQuerySignature"),
    ("https://www.instagram.com/PrivatePathSignature/", "PrivatePathSignature"),
)


def task(directory, url, *, media=True):
    options = TaskOptions()
    if media:
        options.media = {"version": 1, "selected": True, "candidate": {
            "url": url, "kind": "audio", "mime": "audio/mp4", "evidence": ["html:audio"]}}
    return TaskSpec(url, "sites", "single", str(directory), options=options)


@pytest.mark.parametrize("url,secret", URLS)
def test_finished_media_log_redacts_header_and_filename_without_mutating_spec(og_tmp, monkeypatch, url, secret):
    own = og_tmp / "task-logs"
    monkeypatch.setattr(TS, "logs_dir", lambda: own)
    spec = task(og_tmp, url)
    state = TS.TaskState(spec, status=TS.DONE, started=1.0, ended=2.0, message="完成")
    state.logs.append(("00:00:01", "info", "已保存媒体"))
    TS._write_log(state)
    files = tuple(own.rglob("*.log"))
    assert len(files) == 1
    text = files[0].read_text("utf-8")
    assert text.splitlines()[0] == "链接: " + redact_url(url)
    assert secret.casefold() not in (str(files[0]) + text).casefold()
    assert "_sites_media_" in files[0].name
    assert "已保存媒体" in text and "状态: 完成" in text
    assert state.spec.url == url and state.spec.to_dict()["url"] == url
    assert state.spec.options.media["candidate"]["url"] == url


@pytest.mark.parametrize("url,secret", URLS)
def test_ordinary_task_log_keeps_original_header_and_filename(og_tmp, monkeypatch, url, secret):
    own = og_tmp / "ordinary-logs"
    monkeypatch.setattr(TS, "logs_dir", lambda: own)
    state = TS.TaskState(task(og_tmp, url, media=False), status=TS.DONE, started=1.0, ended=2.0)
    TS._write_log(state)
    files = tuple(own.rglob("*.log"))
    assert len(files) == 1
    assert files[0].read_text("utf-8").splitlines()[0] == "链接: " + TS.redact_sensitive_url(url)
    if "signature=" in url:
        assert secret not in files[0].read_text("utf-8")
        assert "signature=[redacted]" in files[0].read_text("utf-8")
    else:
        assert secret in files[0].read_text("utf-8")
    assert "_sites_media_" not in files[0].name
    assert state.spec.url == url and state.spec.to_dict()["url"] == url


def test_media_log_filename_does_not_route_the_actual_payload_url(og_tmp, monkeypatch):
    own = og_tmp / "unrouted-logs"
    monkeypatch.setattr(TS, "logs_dir", lambda: own)
    monkeypatch.setattr(TS, "classify", lambda _url: pytest.fail("media log must not classify the payload"))
    state = TS.TaskState(task(og_tmp, URLS[0][0]), status=TS.DONE, started=1.0, ended=2.0)
    TS._write_log(state)
    assert len(tuple(own.rglob("*.log"))) == 1


class IdleThread:
    def is_alive(self):
        return False

    def join(self, timeout=None):
        return None


@pytest.mark.parametrize("media", (False, True))
def test_real_scheduler_start_log_redacts_only_media_task(og_tmp, fresh_appdata, monkeypatch, caplog, media):
    url, secret = URLS[0]
    spec = task(og_tmp, url, media=media)
    started = []
    sched = S.Scheduler(lambda: (1, {"sites": 1}), lambda _state: None)
    sched.set_paused(True)
    monkeypatch.setattr(sched, "_local_gates", lambda _now: (set(), [], []))
    monkeypatch.setattr(sched, "_start_task_thread", lambda ids, target, args=(), name=None:
                        started.append(ids) or IdleThread())
    try:
        state = sched.add(spec)
        with caplog.at_level(logging.INFO, logger="cozone.scheduler"):
            sched._tick()
        records = [record.getMessage() for record in caplog.records
                   if record.name == "cozone.scheduler" and record.getMessage().startswith("开始任务 ")]
        assert started == [(state.id,)] and len(records) == 1
        if media:
            assert secret not in records[0] and redact_url(url) in records[0]
        else:
            assert TS.redact_sensitive_url(url) in records[0]
            assert secret not in records[0] and "signature=[redacted]" in records[0]
        assert state.spec.url == url and state.spec.to_dict()["url"] == url
        state.status = S.DONE
    finally:
        sched.shutdown()


REDIRECT = "HTTPS://redirect.example.test/PrivateRedirectPath?token=PrivateRedirectToken"


@pytest.mark.parametrize("media", (False, True))
def test_saved_task_log_redacts_message_and_restored_lines_only_for_media(og_tmp, monkeypatch, media):
    own = og_tmp / "message-logs"
    monkeypatch.setattr(TS, "logs_dir", lambda: own)
    url, secret = URLS[0]
    message = f"请求失败 {url}，下一跳 {REDIRECT}；请重试"
    state = TS.TaskState(task(og_tmp, url, media=media), status=TS.FAILED, message=message, started=1.0, ended=2.0)
    state.logs.append(("00:00:01", "error", message))
    TS._write_log(state)
    text = next(own.rglob("*.log")).read_text("utf-8")
    if media:
        assert secret not in text and "PrivateRedirect" not in text
        assert redact_url(url) in text and redact_url(REDIRECT) in text
        assert "请求失败" in text and "下一跳" in text and "请重试" in text
    else:
        assert TS.redact_sensitive_text(message) in text
        assert secret not in text and "PrivateRedirectToken" not in text
        assert "signature=[redacted]" in text and "token=[redacted]" in text
        assert "PrivateRedirectPath" in text
    assert state.message == message and state.logs[-1][-1] == message and state.spec.url == url


@pytest.mark.parametrize("media", (False, True))
def test_result_history_message_is_redacted_but_execution_and_owner_urls_remain(og_tmp, fresh_appdata, media):
    url, secret = URLS[0]
    message = f"请求失败 {url} redirect {REDIRECT}"
    scheduler = S.Scheduler(lambda: (0, {}), lambda _state: None)
    scheduler.set_paused(True)
    try:
        state = scheduler.add(task(og_tmp, url, media=media))
        binding = S.ResultOwnerRef.capture(state)
        event = dict(kind="file", status="fail", path=str(og_tmp / "captured.m4a"), message=message)
        scheduler._record_task_result(state, {"token": "test-media-attempt"}, binding, **event)
        assert len(state.result_history.records) == 1
        saved = state.result_history.records[0].message
        if media:
            assert secret not in saved and "PrivateRedirect" not in saved
            assert redact_url(url) in saved and redact_url(REDIRECT) in saved
            assert "请求失败" in saved and "redirect" in saved
            history_json = json.dumps(state.to_dict()["result_history"], ensure_ascii=False)
            assert secret not in history_json and "PrivateRedirect" not in history_json
        else:
            assert saved == TS.redact_sensitive_text(message)
            assert secret not in saved and "PrivateRedirectToken" not in saved
            assert "signature=[redacted]" in saved and "token=[redacted]" in saved
            assert "PrivateRedirectPath" in saved
        assert event["message"] == message and binding.matches(state)
        assert binding.url == state.spec.url == url
        assert state.to_dict()["spec"]["url"] == url
    finally:
        scheduler.shutdown()


MODES = ("ordinary", "captured", "invalid")


def mode_task(directory, mode):
    spec = task(directory, URLS[0][0], media=mode != "ordinary")
    if mode == "invalid":
        spec.options.media = {"invalid": True}  # malformed nonempty intent still gets conservative diagnostics
    return spec


def assert_diagnostic_text(text, mode):
    if mode == "ordinary":
        assert "PrivateQuerySignature" not in text and "PrivateRedirectToken" not in text
        assert "signature=[redacted]" in text and "token=[redacted]" in text
        assert "/audio.m4a" in text and "PrivateRedirectPath" in text
    else:
        assert "PrivateQuerySignature" not in text and "PrivateRedirect" not in text
        assert "https://cdn.example.test/" in text and "https://redirect.example.test/" in text
    assert "失败" in text


@pytest.mark.parametrize("mode", MODES)
def test_serialized_status_message_is_safe_but_execution_url_and_live_state_are_unchanged(og_tmp, mode):
    message = f"失败 {URLS[0][0]} redirect {REDIRECT}"
    state = TS.TaskState(mode_task(og_tmp, mode), status=TS.FAILED, message=message)
    encoded = state.to_dict()
    assert_diagnostic_text(encoded["message"], mode)
    assert encoded["spec"]["url"] == state.spec.url == URLS[0][0]
    assert state.message == message


@pytest.mark.parametrize("mode", MODES)
def test_scheduler_memory_log_redacts_before_appending_without_changing_caller_text(og_tmp, fresh_appdata, mode):
    message = f"失败 {URLS[0][0]} redirect {REDIRECT}"
    sched = S.Scheduler(lambda: (0, {}), lambda _state: None)
    sched.set_paused(True)
    try:
        state = sched.add(mode_task(og_tmp, mode))
        sched._log(state, "error", message)
        assert state.logs[-1][1] == "error"
        assert_diagnostic_text(state.logs[-1][2], mode)
        assert message == f"失败 {URLS[0][0]} redirect {REDIRECT}"
        assert state.spec.url == URLS[0][0]
    finally:
        sched.shutdown()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("last_only", (False, True))
def test_real_finish_keeps_signed_urls_out_of_state_and_global_completion_log(
        og_tmp, fresh_appdata, monkeypatch, caplog, mode, last_only):
    message = f"失败 {URLS[0][0]} redirect {REDIRECT}"
    own = og_tmp / "finish-logs"
    monkeypatch.setattr(TS, "logs_dir", lambda: own)
    sched = S.Scheduler(lambda: (0, {}), lambda _state: None, auto_retry=lambda: 0)
    sched.set_paused(True)
    try:
        state = sched.add(mode_task(og_tmp, mode))
        state.status, state.started = S.RUNNING, 1.0
        errors = [] if last_only else [message]
        with caplog.at_level(logging.INFO, logger="cozone.scheduler"):
            sched._finish_guard(state, errors, False, message if last_only else "",
                                kind=None if last_only else S.ErrorKind.PERMANENT, root_ok=True, completed=True)
        assert state.status == S.FAILED
        assert_diagnostic_text(state.message, mode)
        if last_only:
            assert "没有找到可下载的内容" in state.message
        records = [row.getMessage() for row in caplog.records
                   if row.name == "cozone.scheduler" and state.id in row.getMessage()]
        assert records
        assert_diagnostic_text("\n".join(records), mode)
        assert_diagnostic_text(state.to_dict()["message"], mode)
        assert_diagnostic_text(next(own.rglob("*.log")).read_text("utf-8"), mode)
        assert errors == ([] if last_only else [message])
        assert state.spec.url == state.to_dict()["spec"]["url"] == URLS[0][0]
    finally:
        sched.shutdown()


@pytest.mark.parametrize("mode", MODES)
def test_finish_exception_fallback_redacts_scheduler_trace_and_recovery_status(
        og_tmp, fresh_appdata, monkeypatch, mode):
    message = f"失败 {URLS[0][0]} redirect {REDIRECT}"
    traces = []
    sched = S.Scheduler(lambda: (0, {}), lambda _state: None)
    sched.set_paused(True)

    def broken_finish(*_args, **_kwargs):
        raise RuntimeError(message)

    monkeypatch.setattr(sched, "_finish", broken_finish)
    monkeypatch.setattr(S, "_scheduler_log", lambda section, text: traces.append((section, text)))
    try:
        state = sched.add(mode_task(og_tmp, mode))
        state.status = S.RUNNING
        sched._finish_guard(state, [], False)
        assert len(traces) == 1 and traces[0][0] == "finish " + state.id
        assert_diagnostic_text(traces[0][1], mode)
        assert_diagnostic_text(state.message, mode)
        assert state.spec.url == state.to_dict()["spec"]["url"] == URLS[0][0]
    finally:
        sched.shutdown()
