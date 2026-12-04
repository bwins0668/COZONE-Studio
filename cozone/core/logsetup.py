"""File logging for the GUI process.

Worker processes report through the ``@@OG`` event protocol, but code that runs *inside* the GUI
process (``core.updater`` uses ``logging.getLogger("cozone.updater")``, the scheduler's automatic
update path, ...) has no handler by default, so its diagnostics were lost.  ``setup_logging()``
attaches one rotating file handler (``%APPDATA%\\COZONE\\logs\\app.log``, 1 MB x 3) to the
``cozone`` logger; every ``cozone.*`` logger propagates into it.

Call once at start-up (``gui/app.py``)::

    from ..core.logsetup import setup_logging; setup_logging()

v0.17: Qt's own warnings / criticals / fatals (``qt_message_handler``, installed by ``gui/app.py``'s ``run_gui``) and
exceptions Python could not raise (``unraisable_hook``: ``__del__`` ...) go into app.log as well; a download process
turns on faulthandler on its stderr (``enable_worker_faulthandler``: the traceback of a native crash reaches the
task's log through the event stream).

Security depth (B7): the Qt message handler scrubs its text centrally - :func:`redact_sensitive_text`
(the six rules of ``core/javdb_session``: tokens, auth headers, signed URLs) runs before the text reaches
app.log, crash.log, stderr or the previous handler.
"""
from __future__ import annotations

import logging
import re
import sys
import threading
import time
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOGGER_NAME = "cozone"
FILE_NAME = "app.log"
MAX_BYTES = 1_000_000
BACKUPS = 3
_FMT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
# gallery-dl renames the standard level names to lower case on import (``logging.addLevelName``),
# so ``%(levelname)s`` would depend on import order: use fixed names instead
_LEVEL_NAMES = {logging.DEBUG: "DEBUG", logging.INFO: "INFO", logging.WARNING: "WARNING",
                logging.ERROR: "ERROR", logging.CRITICAL: "CRITICAL"}


class _StableFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        record.levelname = _LEVEL_NAMES.get(record.levelno, str(record.levelname).upper())
        return super().format(record)


def setup_logging(level: int = logging.INFO, folder: Path | None = None) -> Path | None:
    """Attach the rotating ``app.log`` handler to the ``cozone`` logger (idempotent).

    Returns the log file path, or None when the log directory is not writable (logging must
    never prevent the application from starting)."""
    log = logging.getLogger(LOGGER_NAME)
    for h in log.handlers:
        if getattr(h, "_og_app_log", False):
            return Path(h.baseFilename)
    try:
        if folder is None:
            from .settings import logs_dir
            folder = logs_dir()
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / FILE_NAME
        handler = RotatingFileHandler(path, maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8")
    except OSError:
        return None
    handler.setFormatter(_StableFormatter(_FMT))
    handler._og_app_log = True  # type: ignore[attr-defined]
    log.addHandler(handler)
    if log.level == logging.NOTSET or log.level > level:
        log.setLevel(level)
    return path


# ---------------------------------------------------------------- v0.17 Qt's own messages, unraisable exceptions
QT_REPEAT_S = 60.0                  # the same Qt message goes into app.log at most once per this many seconds
_QT_SEEN_MAX = 512
CRASH_FILE = "crash.log"


# B7 / A11 item 1 - centralized redaction of the Qt message text.  The six rules and the function below are
# a verbatim copy of core/javdb_session.py's _REDACTION_RULES / redact_sensitive_text: logsetup must not
# depend on javdb_session (no reverse dependency, no DPAPI ctypes load at import time).  The scrub runs
# before the dedup key, app.log, crash.log, stderr and the previous handler, so a token-bearing URL that a
# page logs through console.error/console.warn (or WebEngine itself) can never reach the log files.
_RE_SENSITIVE_HEADER: re.Pattern[str] = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])"
    r"((?:Set-Cookie|Cookie|Proxy-Authorization|Authorization|"
    r"X-CSRF-Token|X-Auth-Token|X-Api-Key)[ \t]*:[ \t]*)"
    r"([^\r\n]+)"
)
_RE_BEARER_TOKEN: re.Pattern[str] = re.compile(
    r"(?i)\b(Bearer[ \t]+)(?!\[REDACTED\])([^\s\"';,<>)\]]+)"
)
_RE_INLINE_COOKIE: re.Pattern[str] = re.compile(
    r"(?i)\b(_jdb_session|remember_me_token|remember_user_token|remember_token|"
    r"remember_me|cf_clearance|session_id|csrf_token|authenticity_token|"
    r"access_token|refresh_token)=([^;\s&\"'<>]+)"
)
_RE_SIGNED_QUERY: re.Pattern[str] = re.compile(
    r"(?i)([?&](?:token|sig|signature|sign|key|apikey|api_key|expires|exp|auth|"
    r"auth_token|access_token|secret|ticket|pass|password|session_id|csrf_token)=)"
    r"([^&\s\"'#<>]+)"
)
_RE_URL_CREDENTIALS: re.Pattern[str] = re.compile(
    r"(?i)(https?|socks5h?|socks4a?)://([^:@/\s]*):([^@/\s]*)@"
)
_RE_URL_USERINFO: re.Pattern[str] = re.compile(
    r"(?i)(https?|socks5h?|socks4a?)://(?!\[REDACTED\]@)([^:@/\s]+)@"
)
_REDACTION_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (_RE_SENSITIVE_HEADER, r"\1[REDACTED]"),
    (_RE_BEARER_TOKEN, r"\1[REDACTED]"),
    (_RE_INLINE_COOKIE, r"\1=[REDACTED]"),
    (_RE_SIGNED_QUERY, r"\1[REDACTED]"),
    (_RE_URL_CREDENTIALS, r"\1://[REDACTED]:[REDACTED]@"),
    (_RE_URL_USERINFO, r"\1://[REDACTED]@"),
)


def redact_sensitive_text(text: str) -> str:
    """Mask HTTP auth/cookie headers, Bearer tokens, inline session tokens,
    signed query params, and URL/proxy credentials while preserving diagnostics.
    """
    raw = "" if text is None else str(text)
    if not raw:
        return ""
    redacted = raw
    for pattern, replacement in _REDACTION_RULES:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def qt_message_handler(log: logging.Logger | None = None, clock=time.monotonic, crash_file=None, forward=None):
    """A ``qInstallMessageHandler`` handler: Qt's warnings, criticals and fatals go into app.log (one line; the same
    text at most once per QT_REPEAT_S), a fatal one first into crash.log (``crash_file()`` -> path).  ``forward``:
    the handler that was there before (Qt's default output goes on: the text to stderr when there was none).  It
    only appends to files and never calls into Qt (it may run on any thread, also during a fatal error).
    The text is scrubbed first (:func:`redact_sensitive_text`): tokens and auth material never reach
    disk or stderr."""
    log = log or logging.getLogger(LOGGER_NAME + ".qt")
    seen: dict = {}
    lock = threading.Lock()

    def handler(mode, context, message) -> None:
        try:
            level = _qt_level(mode)
            text = redact_sensitive_text(message)
            if level >= logging.CRITICAL:
                _append_crash(crash_file, text)
            if level >= logging.WARNING:
                now = clock()
                key = (level, text)
                with lock:
                    last = seen.get(key)
                    fresh = last is None or now - last >= QT_REPEAT_S
                    if fresh:
                        if len(seen) >= _QT_SEEN_MAX:
                            seen.clear()
                        seen[key] = now
                if fresh:
                    where = ""
                    if context is not None and getattr(context, "category", None) not in (None, "", "default"):
                        where = f"[{context.category}] "
                    log.log(level, "Qt：%s%s", where, text)
        except Exception:  # noqa: BLE001 - a message handler must never raise
            pass
        try:
            if forward is not None:
                forward(mode, context, text)
            elif sys.stderr is not None:
                sys.stderr.write(f"{text}\n")
        except Exception:  # noqa: BLE001
            pass

    return handler


def _qt_level(mode) -> int:
    """QtMsgType -> a logging level (debug and info: DEBUG, never written to app.log)."""
    name = getattr(mode, "name", str(mode))
    return {"QtWarningMsg": logging.WARNING, "QtCriticalMsg": logging.ERROR,
            "QtFatalMsg": logging.CRITICAL}.get(name, logging.DEBUG)


def _append_crash(crash_file, text: str) -> None:
    try:
        path = crash_file() if callable(crash_file) else crash_file
        if path is None:
            from .settings import logs_dir
            path = logs_dir() / CRASH_FILE
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"\n==== {time.strftime('%Y-%m-%d %H:%M:%S')} Qt 致命错误：{text}\n")
    except Exception:  # noqa: BLE001
        pass


def unraisable_hook(log: logging.Logger | None = None, forward=None, clock=time.monotonic):
    """A ``sys.unraisablehook``: an exception Python could not raise (in ``__del__``, a weakref callback, a GC'd
    generator ...) goes into app.log with its traceback, the same place at most once per QT_REPEAT_S; ``forward``
    (the hook before) still runs."""
    log = log or logging.getLogger(LOGGER_NAME)
    seen: dict = {}

    def hook(args) -> None:
        try:
            tb = args.exc_traceback
            last = traceback.extract_tb(tb)[-1] if tb is not None else None
            key = (getattr(args.exc_type, "__name__", "?"), last.filename if last else "", last.lineno if last else 0)
            now = clock()
            if key not in seen or now - seen[key] >= QT_REPEAT_S:
                if len(seen) >= _QT_SEEN_MAX:
                    seen.clear()
                seen[key] = now
                try:
                    what = repr(args.object)[:200] if args.object is not None else ""
                except Exception:  # noqa: BLE001 - a broken __repr__
                    what = type(args.object).__name__
                text = "".join(traceback.format_exception(args.exc_type, args.exc_value, tb))
                log.error("无法抛出的异常（%s %s）：\n%s", args.err_msg or "Exception ignored in", what, text)
        except Exception:  # noqa: BLE001 - the hook itself must never raise
            pass
        if forward is not None:
            try:
                forward(args)
            except Exception:  # noqa: BLE001
                pass

    return hook


def enable_worker_faulthandler() -> bool:
    """A download process (``--worker``): a native crash prints its traceback on stderr, which the scheduler reads
    as part of the event stream - it lands in the task's log.  False when stderr is no real file."""
    try:
        import faulthandler

        if sys.stderr is None:
            return False
        faulthandler.enable(file=sys.stderr, all_threads=True)
        return True
    except (AttributeError, ValueError, OSError, RuntimeError):
        return False


def teardown_logging() -> None:
    """Remove the handler installed by :func:`setup_logging` (tests)."""
    log = logging.getLogger(LOGGER_NAME)
    for h in list(log.handlers):
        if getattr(h, "_og_app_log", False):
            log.removeHandler(h)
            h.close()
