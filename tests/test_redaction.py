"""Security depth B7 (A11 item 1): ``logsetup.qt_message_handler`` scrubs token-bearing Qt messages centrally.

A page's ``console.error`` / ``console.warn`` and WebEngine's own warnings reach ``app.log`` / ``crash.log`` /
stderr through this handler.  The six ``_REDACTION_RULES`` (the same as ``core/javdb_session``'s) must mask
tokens, auth headers, signed query params and URL credentials before anything is written or forwarded - and
must leave clean diagnostic text untouched.  The Qt side is faked (``_Mode``): pure-python, offline, no
QApplication needed.
"""
from __future__ import annotations

import logging
import sys

from cozone.core import logsetup


class _Mode:
    def __init__(self, name):
        self.name = name


class _Records(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines: list = []

    def emit(self, record):
        self.lines.append((record.levelno, record.getMessage()))


def _handler(rec, crash_file=None, forward=None):
    log = logging.getLogger("og-test-redaction")
    log.propagate = False
    for existing in list(log.handlers):
        log.removeHandler(existing)
    log.addHandler(rec)
    return logsetup.qt_message_handler(log, clock=lambda: 0.0, crash_file=crash_file, forward=forward)


def test_qt_warning_with_token_url_is_redacted_in_the_log():
    rec = _Records()
    handler = _handler(rec)
    handler(_Mode("QtWarningMsg"), None, "JS: load failed https://example.invalid/v/abc?token=SECRET123&sig=abcd99")
    assert rec.lines == [(logging.WARNING,
                          "Qt：JS: load failed https://example.invalid/v/abc?token=[REDACTED]&sig=[REDACTED]")]
    assert "SECRET123" not in rec.lines[0][1] and "abcd99" not in rec.lines[0][1]


def test_qt_fatal_masks_authorization_and_bearer_in_crash_log(og_tmp):
    rec = _Records()
    crash = og_tmp / "crash.log"
    handler = _handler(rec, crash_file=crash)
    handler(_Mode("QtFatalMsg"), None, "request failed: Authorization: Bearer abc123def456 retry later")
    text = crash.read_text("utf-8")
    assert "Qt 致命错误：" in text
    assert "[REDACTED]" in text and "abc123def456" not in text
    assert rec.lines == [(logging.CRITICAL, "Qt：request failed: Authorization: [REDACTED]")]


def test_clean_qt_messages_are_not_mangled():
    rec = _Records()
    handler = _handler(rec)
    clean = [
        "QWidget::repaint: Recursive repaint detected",
        "Cannot create children for a parent that is in a different thread",
        "QPixmap: Cannot create a QPixmap outside the GUI thread",
    ]
    for message in clean:
        handler(_Mode("QtWarningMsg"), None, message)
    assert rec.lines == [(logging.WARNING, "Qt：" + message) for message in clean]
    assert not any("[REDACTED]" in line for _, line in rec.lines)


def test_forward_and_stderr_fallback_receive_redacted_text(monkeypatch, og_tmp):
    import io

    forwarded: list = []
    handler = _handler(_Records(), crash_file=og_tmp / "crash.log",
                       forward=lambda _m, _c, text: forwarded.append(text))
    handler(_Mode("QtWarningMsg"), None, "GET https://example.invalid/api?access_token=tok123 failed")
    assert forwarded == ["GET https://example.invalid/api?access_token=[REDACTED] failed"]
    assert "tok123" not in forwarded[0]

    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)
    fallback = _handler(_Records(), crash_file=og_tmp / "crash.log")
    fallback(_Mode("QtWarningMsg"), None, "GET https://example.invalid/api?access_token=tok456 failed")
    written = stderr.getvalue()
    assert "tok456" not in written and "access_token=[REDACTED]" in written


def test_dedup_key_is_computed_after_redaction():
    # two different secrets scrub to the same text: the second message must not be
    # written again (the scrub runs before the dedup key, not after the log call)
    rec = _Records()
    handler = _handler(rec)
    handler(_Mode("QtWarningMsg"), None, "https://example.invalid/v/1?token=AAA111")
    handler(_Mode("QtWarningMsg"), None, "https://example.invalid/v/1?token=BBB222")
    assert rec.lines == [(logging.WARNING, "Qt：https://example.invalid/v/1?token=[REDACTED]")]
    assert "AAA111" not in rec.lines[0][1] and "BBB222" not in rec.lines[0][1]


def test_qt_warning_lands_in_app_log_redacted(og_tmp):
    # the real chain: the default "cozone.qt" logger propagates into the rotating app.log
    try:
        path = logsetup.setup_logging(folder=og_tmp / "logs")
        assert path is not None
        handler = logsetup.qt_message_handler()
        handler(_Mode("QtWarningMsg"), None, "load error https://example.invalid/v/abc?token=SECRET123")
        for h in logging.getLogger("cozone").handlers:
            h.flush()
        text = path.read_text("utf-8")
        assert "SECRET123" not in text
        assert "token=[REDACTED]" in text
        assert "WARNING cozone.qt: Qt：" in text
    finally:
        logsetup.teardown_logging()


def test_rules_stay_in_parity_with_javdb_session():
    from cozone.core import javdb_session

    mine = [(p.pattern, p.flags, repl) for p, repl in logsetup._REDACTION_RULES]
    canonical = [(p.pattern, p.flags, repl) for p, repl in javdb_session._REDACTION_RULES]
    assert mine == canonical
    samples = (
        "",
        "plain diagnostic line: QWidget::resize",
        "Authorization: Basic dXNlcjpwYXNz",
        "Bearer eyJhbGciOi.eyJzdWIi.123sig",
        "https://example.invalid/v/abc?token=SECRET123&sig=abcd456",
        "Cookie: _jdb_session=fixture-token; path=/",
        "proxy http://user:pass@proxy.example:8080/",
        "https://user@javdb.com/",
    )
    for raw in samples:
        assert logsetup.redact_sensitive_text(raw) == javdb_session.redact_sensitive_text(raw), raw
