"""Event protocol between a worker process and the scheduler.

The worker prints one JSON object per line on stdout, prefixed with ``@@OG ``.
Any other stdout/stderr line (e.g. printed by gallery-dl or yt-dlp) is treated
as a plain log line, so engines never have to silence third-party output.

Event shapes (key ``t`` is the type):
  {"t": "log",   "level": "info|warn|error|debug", "msg": str}
  {"t": "total", "n": int}                    # number of media files expected so far
  {"t": "file",  "status": "ok|skip|fail", "path": str, "msg": str, "dry_run": true?, "local": true?,
   "listing": false?, "skip_explanation": str?}
        # dry_run (only present when true): a probe run (TaskOptions.dry_run) *planned* this file
        # but wrote nothing - status "ok", msg "dry-run"; consumers must not index it
        # local (v0.12, only on a "fail", only when true): this machine's problem (full disk ...), not the
        # file's; it counts in ``fail`` but never in ``Emitter.failed`` (the listing markers)
        # listing (v0.13, only present when false): a side file (``Emitter.side``, e.g. B站 图文 next to the videos):
        # counted and indexed as usual, but no folder and no failure of the task's listings (their markers)
  {"t": "settled", "folder": str, "n": int}   # v0.13 ``Emitter.settled``: the listing of ``folder`` ended complete
        # and its downloads are done, no interruption marks it any more; n = its saved listing files (since the last)
  {"t": "rate_limited", "wait": float, "msg": str, "cut": true?}    # an engine waits out a rate limit itself: the
        # scheduler cools the platform down; v0.13 cut (``Emitter.rate_cut``): a listing was cut short by it, same
        # cooldown (the flag only changes the wording)
  {"t": "route", "url": str, "kind": str}     # v0.12: what a share short link resolved to
  {"t": "reason", "code": str, "section": str?}   # v0.16 ``Emitter.reason`` / ``errors.tell_reason``: why the attempt
        # ends (a task_state.REASONS code: soft_block, anon_refused ...); section = the part of a listing it is about
  {"t": "bytes", "name": str, "done": int, "total": int|null}   # optional per-file progress
  {"t": "error", "msg": str, "kind": str|null, "need_login": bool, "need_verify": bool, "local": str?}
        # kind: core/errors.ErrorKind value (permanent | transient | rate_limited | need_login |
        # need_verify | unsupported | incomplete | local); need_login is kept for older consumers;
        # need_verify (v0.11) = kind "need_verify" (need_login stays false for it);
        # local (v0.12, only present when set): "disk" | "root" | "net" of a kind "local" error
  {"t": "done",  "ok": int, "skip": int, "fail": int, "incomplete": bool, "stopped": true?}
        # incomplete: a listing could not be fully enumerated (rate limit / API failure);
        # whatever was downloaded is fine but the incremental "caught up" state must not advance
        # stopped (v0.14, only present when true): the worker stopped because the scheduler asked it to (a stop
        # control line, ``StopRequested``); a ``done`` without it means the task completed
  {"t": "transfer", "name": str, "folder": str, "state": str, "done": int, "total": int, "got": int, "down": int,
   "up": int, "uploaded": int, "peers": int, "seeds": int, "eta": int|null, "files": int, "hint": str}
        # v0.14 ``Emitter.transfer``, a long task's (BT) progress: state = one of TRANSFER_STATES; done / total = bytes
        # of the wanted data on disk / in all (total 0 = not known yet); got = payload bytes this worker received and
        # kept (monotonic within the worker; the scheduler adds its increments to the task's traffic); down / up =
        # bytes per second now; uploaded = bytes uploaded in all; peers / seeds = connected now; eta = seconds left
        # (null = unknown); files = wanted files; folder = the torrent's folder (the task's folder); hint = what
        # holds the speed back ('' = nothing)

Lines from the scheduler to a long task's worker (v0.14, its stdin stays open after the spec line, one JSON object
per line; ``worker_proc.send_control`` / ``start_control`` -> ``Emitter.control``):
  {"op": "stop", "why": "pause|cancel|exit|restart"}
        # save what is needed to resume (BT: the resume data), then raise ``StopRequested``: no error event, only
        # ``done`` with ``"stopped": true``; every ``why`` is handled alike (it only names the reason); EOF on the
        # channel (the scheduler is gone) is a stop with ``why`` exit
"""
from __future__ import annotations

import collections
import json
import math
import os
import sys
import threading
import time
from typing import Optional

from .errors import REASON_EVENT, LocalError, local_kind

PREFIX = "@@OG "
# v0.12: the text of a LocalError reported through ``f"{type(e).__name__}: {e}"`` (engines' pool jobs)
_LOCAL_TYPES = ("LocalError", "DiskFullError", "NetworkDownError")
MAX_FAILED = 500          # failed paths kept for the incomplete marker (v0.11)
# v0.13 ``Emitter.rate_cut``: the cooldown it asks for = ``scheduler.retry_delay(1, rate_limited=True)`` (20 s x 6;
# a number here: the scheduler imports this module)
RATE_CUT_WAIT = 120.0
# v0.14: never a cooldown longer than this from one wait an engine announces (``rate_cut`` / ``rate_wait``), nor from
# one log line (task_state.parse_rate_limit_wait)
RATE_WAIT_MAX = 6 * 3600.0
# v0.14 ``Emitter.transfer``: the states of a long task, at most one event per TRANSFER_EVERY seconds (a new state at
# once), one at least every TRANSFER_HEARTBEAT seconds while the engine reports (the scheduler's watchdog heartbeat;
# an engine reports at least that often)
TRANSFER_STATES = ("metadata", "checking", "downloading", "stalled", "moving", "finished")
TRANSFER_EVERY = 1.0
TRANSFER_HEARTBEAT = 30.0
# v0.14 control lines (module docstring): the one op, and the reasons of a stop (with their words for the logs)
STOP_OP = "stop"
STOP_WHYS = ("pause", "cancel", "exit", "restart")
STOP_LABELS = {"pause": "暂停", "cancel": "取消", "exit": "退出", "restart": "重新开始"}


class StopRequested(BaseException):
    """v0.14: the scheduler asked this long task to stop (a ``stop`` control line, ``Control.check``).  The engine saves
    what it needs to resume and raises it; the worker sends no error event, only ``done(stopped=True)``.  A
    BaseException like KeyboardInterrupt, so no ``except Exception`` of an engine swallows it."""

    def __init__(self, why: str = ""):
        super().__init__(why)
        self.why = str(why or "")


class Control:
    """v0.14 ``Emitter.control``: the control lines a long task's worker received (``worker_proc.start_control`` puts
    them here; nothing ever arrives in any other process).  Thread-safe.  ``stopped`` / ``why``: a stop arrived (the
    first one's reason); ``wait(secs)`` sleeps until one does; ``check()`` raises ``StopRequested`` once one did."""

    def __init__(self):
        self._lock = threading.Lock()
        self._ops: collections.deque = collections.deque()
        self._stop = threading.Event()
        self.why = ""

    def put(self, op: dict) -> None:
        if not isinstance(op, dict):
            return
        with self._lock:
            self._ops.append(dict(op))
            if op.get("op") == STOP_OP and not self._stop.is_set():
                self.why = str(op.get("why") or "")
                self._stop.set()

    def get(self) -> Optional[dict]:
        """The next control line not taken yet (in order), None when there is none."""
        with self._lock:
            return self._ops.popleft() if self._ops else None

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def wait(self, timeout: Optional[float] = None) -> bool:
        """Sleep up to ``timeout`` seconds; True as soon as a stop arrived (also when it was there already)."""
        return self._stop.wait(timeout)

    def check(self) -> None:
        """Raise ``StopRequested`` when a stop arrived."""
        if self._stop.is_set():
            raise StopRequested(self.why)


def _wait_secs(wait, default: float) -> float:
    """``wait`` as seconds for a ``rate_limited`` event: a positive finite number (else ``default``), at most
    ``RATE_WAIT_MAX``."""
    try:
        w = float(wait)
    except (TypeError, ValueError):
        w = default
    if not math.isfinite(w) or w <= 0:
        w = default
    return min(w, RATE_WAIT_MAX)


def _count(v) -> int:
    """A byte / item count of a transfer event: a non-negative int (junk -> 0)."""
    try:
        n = int(v)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, n)


def plain_path(p: str) -> str:
    """``p`` without Windows' extended-length prefix (gallery-dl reports ``\\\\?\\C:\\...``)."""
    s = str(p or "")
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[8:]
    return s[4:] if s.startswith("\\\\?\\") else s


def folder_key(folder) -> str:
    """v0.13: ``folder`` as the file system compares it (no extended-length prefix, separators and case folded)."""
    return os.path.normcase(os.path.abspath(plain_path(str(folder))))


class Emitter:
    """Thread-safe event writer used inside worker processes."""

    def __init__(self, stream=None):
        self._stream = stream or sys.__stdout__
        self._lock = threading.Lock()
        self.ok = 0
        self.skip = 0
        self.fail = 0
        self._total = 0
        self._last_bytes = 0.0
        self.incomplete = False
        self.incomplete_reason = ""
        # v0.11: what the worker needs to settle the listing markers after the engine returned
        self.failed: list[str] = []      # path (or post id / URL) of every failed file, in order
        self.folders: dict[str, None] = {}   # folders of real (not dry-run) file events, in order
        self.local_fail = 0              # v0.12: fails reported with local=True (also counted in ``fail``)
        # v0.12: what stopped this task because of this machine (a LocalError; the downloaders set it, a local
        # "fail" does too) -- every downloader / runner of the task stops on it, the worker reads it at the end --,
        # the folders of real "ok" files, the folders of local fails and the first local fail's message
        self.local_error: LocalError | None = None
        self.saved_folders: dict[str, None] = {}
        self.local_folders: dict[str, None] = {}
        self.local_msg = ""
        self._saved_n: dict[str, int] = {}   # v0.13: saved listing files per folder of saved_folders (``settled``)
        # v0.14: the scheduler's control lines (a long task's ``--worker`` only) and the last transfer event sent
        self.control = Control()
        self._xfer_state: Optional[str] = None
        self._xfer_key: tuple = ()
        self._xfer_at = 0.0

    def _send(self, ev: dict) -> None:
        line = PREFIX + json.dumps(ev, ensure_ascii=False)
        with self._lock:
            try:
                self._stream.write(line + "\n")
                self._stream.flush()
            except Exception:
                pass

    # -- public API for engines ------------------------------------------------
    def log(self, msg: str, level: str = "info") -> None:
        self._send({"t": "log", "level": level, "msg": str(msg)})

    def warn(self, msg: str) -> None:
        self.log(msg, "warn")

    def add_total(self, n: int = 1) -> None:
        """Announce that ``n`` more media files were discovered."""
        with self._lock:
            self._total += n
            total = self._total
        self._send({"t": "total", "n": total})

    def file(self, status: str, path: str, msg: str = "", dry_run: bool = False, local: bool = False,
             listing: bool = True, skip_explanation: str = "") -> None:
        """``dry_run=True`` marks a *planned* file of a probe run (``TaskOptions.dry_run``): the
        event carries ``"dry_run": true`` and nothing was written to disk (consumers must not
        index it). The old three-argument form keeps working.

        v0.12 ``local=True`` (a "fail" only): this machine failed the file (full disk ...), not the platform.
        It counts in ``fail`` but is not added to ``failed``, so no listing marker records it as a failed file
        that could be given up; the event carries ``"local": true``.  The caller makes sure the gap is
        recorded another way (the worker's ``LOCAL_CUT_REASON`` marker).  A local fail stops the task
        (``local_error``).  Without ``local``: a "fail" whose message is a full disk is local as well, and so is one
        whose message is a network that is down (or a LocalError's text) once the task was stopped that way.

        v0.13 ``listing=False``: a side file (``side()``), no file of the task's listings: it counts in ok / skip /
        fail as usual, and a local fail stops the task as above, but it never enters ``failed``, ``folders``,
        ``saved_folders`` or ``local_folders`` (no listing marker records it, no interruption marks its folder for
        it); the event carries ``"listing": false``."""
        local = bool(local) and status not in ("ok", "skip")
        if not local and status not in ("ok", "skip") and not dry_run:
            text = str(msg or "")
            what = local_kind(text)
            local = what == "disk" or (self.local_error is not None and (bool(what) or text.startswith(_LOCAL_TYPES)))
        listing = bool(listing)
        p = plain_path(str(path))
        folder = os.path.dirname(p) if listing and not dry_run and os.path.isabs(p) else ""
        with self._lock:
            if status == "ok":
                self.ok += 1
                if folder:
                    self.saved_folders.setdefault(folder, None)
                    self._saved_n[folder] = self._saved_n.get(folder, 0) + 1
            elif status == "skip":
                self.skip += 1
            else:
                self.fail += 1
                if local:
                    self.local_fail += 1
                    self.local_msg = self.local_msg or str(msg or "")
                    if folder:
                        self.local_folders.setdefault(folder, None)
                    if self.local_error is None:
                        self.local_error = LocalError(str(msg or ""))
                elif listing and len(self.failed) < MAX_FAILED:
                    self.failed.append(str(path))
            if folder:
                self.folders.setdefault(folder, None)
        ev = {"t": "file", "status": status, "path": str(path), "msg": msg}
        if dry_run:
            ev["dry_run"] = True
        if local:
            ev["local"] = True
        if not listing:
            ev["listing"] = False
        if status == 'skip' and isinstance(skip_explanation, str) and skip_explanation:
            ev['skip_explanation'] = skip_explanation
        self._send(ev)

    def existing_skip(self, path: str, explanation: str) -> None:
        """Preserve legacy skip message/counters while giving new result views the actual decision explanation."""
        self.file('skip', path, '已存在', skip_explanation=explanation if explanation != '已存在' else '')

    def side(self) -> "SideEmitter":
        """v0.13: this emitter for side files: its ``file`` passes ``listing=False``, everything else is this emitter
        (counters, ``local_error``, logs, ``add_total`` ...), so ``MediaDownloader(spec, em.side())`` reports side
        files without knowing it."""
        return SideEmitter(self)

    def settled(self, folder) -> bool:
        """v0.13: the listing of ``folder`` ended complete and every download of it is done: from now on no
        interruption of this task (取消 / 暂停 / the watchdog / exit, this machine's problem, an engine error) marks
        the folder for what it saved so far.  It leaves ``saved_folders`` and ``folders`` (``failed`` and
        ``local_folders`` stay: the listing's own failures settle its marker as before) and the ``settled`` event tells
        the scheduler (``n``: this task's saved listing files in the folder since it last settled).  While files of
        the task are still downloading nothing settles: False (a debug line says so)."""
        p = plain_path(str(folder or ""))
        if not p:
            return False
        key = folder_key(p)
        with self._lock:
            pending = self._total - (self.ok + self.skip + self.fail)
            if pending > 0:
                n = -1
            else:
                n = sum(self._saved_n.pop(f) for f in [f for f in self._saved_n if folder_key(f) == key])
                for reg in (self.saved_folders, self.folders):
                    for f in [f for f in reg if folder_key(f) == key]:
                        del reg[f]
        if n < 0:
            self.log(f"列表未结清：还有 {pending} 个文件在下载（{p}）", "debug")
            return False
        self._send({"t": "settled", "folder": p, "n": n})
        return True

    def rate_cut(self, reason: str = "", wait: float = RATE_CUT_WAIT) -> None:
        """v0.13: the platform's rate limit cut a listing short (what was saved stays): the scheduler's
        ``rate_limited`` event with ``RATE_CUT_WAIT`` and ``"cut": true`` cools the platform down as for a rate-limit
        wait (no new task of it starts meanwhile, its throttle goes up); the flag only changes the wording.  v0.14
        ``wait``: another cooldown in seconds (YouTube: an hour), at most ``RATE_WAIT_MAX``."""
        self._send({"t": "rate_limited", "wait": _wait_secs(wait, RATE_CUT_WAIT), "msg": str(reason or ""),
                    "cut": True})

    def rate_wait(self, wait: float, msg: str = "") -> None:
        """v0.14: the engine waits ``wait`` seconds for a rate limit itself (its task goes on afterwards): the scheduler
        cools the platform down for that long as for gallery-dl's 「Waiting … (rate limit)」 line (the task shows
        「限流等待至 HH:MM」 and the watchdog waits as well); at most ``RATE_WAIT_MAX``."""
        self._send({"t": "rate_limited", "wait": _wait_secs(wait, 1.0), "msg": str(msg or "")})

    def bytes(self, name: str, done: int, total: int | None) -> None:
        now = time.monotonic()
        if total and done < total and now - self._last_bytes < 0.25:
            return  # throttle
        self._last_bytes = now
        self._send({"t": "bytes", "name": name, "done": done, "total": total})

    def transfer(self, name: str, folder: str, state: str, done: int, total: int, got: int, down: float, up: float,
                 uploaded: int, peers: int, seeds: int, eta: Optional[float], files: int, hint: str = "") -> bool:
        """v0.14: the progress of a long task (BT), the ``transfer`` event (module docstring).  Sent at most once per
        ``TRANSFER_EVERY`` second - a new ``state`` at once - and, while nothing changed, once per
        ``TRANSFER_HEARTBEAT``: the engine calls it from its status updates (about once a second, at least every 30 s;
        the scheduler's watchdog ends a worker that sends nothing for 30 minutes).  True when the event was sent."""
        try:
            left = float(eta) if eta is not None else -1.0
        except (TypeError, ValueError):
            left = -1.0
        ev = {"t": "transfer", "name": str(name or ""), "folder": plain_path(str(folder or "")),
              "state": str(state or ""), "done": _count(done), "total": _count(total), "got": _count(got),
              "down": _count(down), "up": _count(up), "uploaded": _count(uploaded), "peers": _count(peers),
              "seeds": _count(seeds), "eta": int(left) if math.isfinite(left) and left >= 0 else None,
              "files": _count(files), "hint": str(hint or "")}
        key = tuple(ev.values())
        now = time.monotonic()
        with self._lock:
            new_state = ev["state"] != self._xfer_state
            due = now - self._xfer_at >= TRANSFER_EVERY and (
                key != self._xfer_key or now - self._xfer_at >= TRANSFER_HEARTBEAT)
            if not (new_state or due):
                return False
            self._xfer_state, self._xfer_key, self._xfer_at = ev["state"], key, now
        self._send(ev)
        return True

    def error(self, msg: str, need_login: bool = False, kind: str | None = None,
              need_verify: bool = False, local: str = "") -> None:
        """``kind`` is an ``ErrorKind`` value (see core/errors.py); ``need_login`` stays for
        backwards compatibility and is implied by ``kind == "need_login"``; ``need_verify`` likewise
        by ``kind == "need_verify"`` (and wins over ``need_login`` when no kind is given).
        v0.12 ``local`` ("disk" / "root" / "net"): what this machine's problem is; the event carries it only when
        set (and without another kind it means kind "local")."""
        kind_s = str(getattr(kind, "value", kind)) if kind else None
        if kind_s == "need_login":
            need_login = True
        elif kind_s == "need_verify":
            need_verify = True
        elif not kind_s:
            if need_verify:
                kind_s = "need_verify"
            elif need_login:
                kind_s = "need_login"
            elif local:
                kind_s = "local"
        ev = {"t": "error", "msg": str(msg), "kind": kind_s, "need_login": bool(need_login),
              "need_verify": bool(need_verify)}
        if local:
            ev["local"] = str(local)
        self._send(ev)

    def route(self, url: str, kind: str) -> None:
        """v0.12: a share short link resolved to ``url`` of kind ``kind`` (the scheduler marks a cut-short profile)."""
        self._send({"t": "route", "url": str(url), "kind": str(kind)})

    def reason(self, code: str, section: str = "") -> None:
        """v0.16: why this attempt ends (``errors.tell_reason``): ``code`` is a ``task_state.REASONS`` code,
        ``section`` the part of a listing it is about (「Reels」; '' for none)."""
        ev = {"t": REASON_EVENT, "code": str(code)}
        if section:
            ev["section"] = str(section)
        self._send(ev)

    def stop_local(self, err: BaseException) -> LocalError:
        """v0.12: this machine stopped the task (``err``: a LocalError, or an exception that says so): keep the first
        one in ``local_error`` (every downloader / runner of the task stops on it) and return it."""
        with self._lock:
            if self.local_error is None:
                self.local_error = err if isinstance(err, LocalError) else LocalError(f"{type(err).__name__}: {err}")
            return self.local_error

    def mark_incomplete(self, reason: str = "") -> None:
        """The listing of this task was interrupted: ``done`` will carry ``incomplete: true``."""
        self.incomplete = True
        if reason and not self.incomplete_reason:
            self.incomplete_reason = str(reason)

    def done(self, incomplete: bool = False, stopped: bool = False) -> None:
        """The last event of a worker.  v0.14 ``stopped`` (only after a stop request: ``StopRequested``): the task
        stopped because the scheduler asked it to, it did not complete; the event carries ``"stopped": true``."""
        ev = {"t": "done", "ok": self.ok, "skip": self.skip, "fail": self.fail,
              "incomplete": bool(incomplete or self.incomplete)}
        if stopped:
            ev["stopped"] = True
        self._send(ev)


class SideEmitter:
    """v0.13 ``Emitter.side()``: every attribute and method is the emitter's own (reads, writes and calls go through),
    except ``file``, which reports a side file (``listing=False``, whatever the caller passes)."""

    __slots__ = ("_em",)

    def __init__(self, em: Emitter):
        object.__setattr__(self, "_em", em)

    def file(self, status: str, path: str, msg: str = "", dry_run: bool = False, local: bool = False,
             listing: bool = False, skip_explanation: str = "") -> None:
        extra = {'skip_explanation': skip_explanation} if skip_explanation else {}
        self._em.file(status, path, msg, dry_run=dry_run, local=local, listing=False, **extra)

    def existing_skip(self, path: str, explanation: str) -> None:
        self.file('skip', path, '已存在', skip_explanation=explanation if explanation != '已存在' else '')

    def side(self) -> "SideEmitter":
        return self

    def __getattr__(self, name):
        if name == "_em":                   # (not set yet: a copy being made)
            raise AttributeError(name)
        return getattr(self._em, name)

    def __setattr__(self, name, value):
        setattr(self._em, name, value)

    def __delattr__(self, name):
        delattr(self._em, name)


def parse_line(line: str) -> dict:
    """Turn one worker output line into an event dict."""
    line = line.rstrip("\r\n")
    if line.startswith(PREFIX):
        try:
            return json.loads(line[len(PREFIX):])
        except ValueError:
            pass
    return {"t": "log", "level": "debug", "msg": line}
