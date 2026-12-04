"""Lifetime helpers for the QThreads owned by dialogs (v0.7.1, audit2 A1-A3).

The rule: a ``QThread`` must never be destroyed while it runs - Qt aborts the whole process
(``QThread: Destroyed while thread '' is still running``).  Dialogs used to parent their threads to
themselves and ``wait(timeout)`` in ``closeEvent``; Esc (``reject()``) skips ``closeEvent`` altogether and a
``wait`` that times out (ffmpeg on a big video, a locked database, a slow disk walk) was followed by
``deleteLater`` anyway - both ended in that abort.

Pattern used by every dialog now:

* threads are created **without a parent** and referenced from a Python list on the dialog;
* every close path (``closeEvent``, ``reject``, ``accept``, ``done``) goes through one idempotent
  ``shutdown()`` which cancels the work and hands each thread to :func:`release` instead of waiting;
* :func:`release` keeps a still-running thread alive in :data:`_ORPHANS` and ``deleteLater``s it once its
  ``finished`` signal fires, so the dialog can be deleted right away while the thread ends on its own.

At interpreter exit a still-running orphan would be destroyed by Python's teardown; :func:`_at_exit` waits
for them (bounded, see :data:`EXIT_WAIT_MS`) before that happens - every worker is cancellable, so this is
normally a no-op.

v0.11: :func:`_at_exit` first cancels the released :class:`FnWorker` s (nobody waits for their result any more).
A network lookup (share short links: input preview, 加入订阅, the 订阅 window) blocks in DNS / connect /
redirects for far longer than that wait, and polling ``stop()`` cannot interrupt it, so those run as
``FnWorker(fn, abandon=True)``: the QThread ends as soon as it is cancelled and leaves the call behind on a
daemon thread, which never keeps the process alive and is no QThread Qt could abort over.
"""
from __future__ import annotations

import atexit
import threading
import time
import warnings
from collections.abc import Callable

from PySide6.QtCore import QThread, Signal

# running threads whose owner is gone; drained from their ``finished`` signal
_ORPHANS: set[QThread] = set()
EXIT_WAIT_MS = 8000          # total budget for still-running orphans when the interpreter exits
ABANDON_POLL_S = 0.05        # an abandonable FnWorker checks cancel() this often while its function runs


def disconnect_all(*signals) -> None:
    """``signal.disconnect()`` for each, tolerating signals that have no receiver (PySide warns and may raise
    for those) and objects whose C++ side is already gone."""
    for sig in signals:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                sig.disconnect()
        except (RuntimeError, TypeError):
            pass


def release(t: QThread | None) -> bool:
    """Let ``t`` go without blocking.  Unparents it, ``deleteLater`` when it has already finished, otherwise
    keeps it in :data:`_ORPHANS` until ``finished``.  Returns True when the thread was already done.
    Callers disconnect result signals first (or guard their slots) - the thread may still emit."""
    if t is None:
        return True
    try:
        t.setParent(None)
    except RuntimeError:          # C++ object already gone
        return True
    try:
        running = t.isRunning()
    except RuntimeError:
        return True
    if not running:
        t.deleteLater()
        return True
    _ORPHANS.add(t)
    t.finished.connect(lambda t=t: _drop(t))
    if not t.isRunning():         # finished between the check and the connect: the signal is gone
        _drop(t)
        return True
    return False


def _drop(t: QThread) -> None:
    if t in _ORPHANS:
        _ORPHANS.discard(t)
        try:
            t.deleteLater()
        except RuntimeError:
            pass


def orphans() -> int:
    """Threads released while still running that have not finished yet (tests / diagnostics)."""
    return len(_ORPHANS)


def wait_orphans(timeout_ms: int = EXIT_WAIT_MS) -> bool:
    """Block until every orphan finished or the budget is spent.  True when none is left running."""
    deadline = time.monotonic() + timeout_ms / 1000.0
    for t in list(_ORPHANS):
        left = int((deadline - time.monotonic()) * 1000)
        if left <= 0:
            break
        try:
            t.wait(left)
        except RuntimeError:
            _ORPHANS.discard(t)
    return not any(_alive(t) for t in list(_ORPHANS))


def _alive(t: QThread) -> bool:
    try:
        return t.isRunning()
    except RuntimeError:
        _ORPHANS.discard(t)
        return False


def cancel_orphans() -> int:
    """``cancel()`` every released :class:`FnWorker` that still runs; returns how many.  Only for the exit: an
    owner that still wanted the result released it without cancelling (the short-link lookups)."""
    n = 0
    for t in list(_ORPHANS):
        if isinstance(t, FnWorker) and _alive(t):
            t.cancel()
            n += 1
    return n


def _at_exit() -> None:
    if _ORPHANS:
        cancel_orphans()          # an abandonable worker ends at once, the others at their next stop()
        wait_orphans(EXIT_WAIT_MS)


atexit.register(_at_exit)


class _Abandoned(Exception):
    """An abandonable FnWorker was cancelled while its function still ran."""


class FnWorker(QThread):
    """Run ``fn(stop)`` off the GUI thread; ``done(result, error)`` where ``error`` is None or a short text.
    ``stop()`` is a callable the function may poll to end early; :meth:`cancel` makes it return True.

    ``abandon=True`` (blocking network calls): ``fn`` runs on a daemon thread and this QThread ends as soon as
    :meth:`cancel` is called, without ``done`` (whoever cancels no longer wants the result); the call itself
    finishes on its own or dies with the process.  ``fn`` must not touch Qt objects then."""

    done = Signal(object, object)

    def __init__(self, fn: Callable[[Callable[[], bool]], object], parent=None, abandon: bool = False):
        super().__init__(parent)
        self._fn = fn
        self._cancel = False
        self._abandon = bool(abandon)

    def cancel(self) -> None:
        self._cancel = True

    @property
    def cancelled(self) -> bool:
        return self._cancel

    def run(self) -> None:  # noqa: D401 - QThread entry point
        try:
            r = self._run_abandonable() if self._abandon else self._fn(lambda: self._cancel)
        except _Abandoned:
            return
        except Exception as e:  # noqa: BLE001 - reported to the dialog, never propagated into Qt
            self.done.emit(None, f"{type(e).__name__}: {e}"[:300])
            return
        self.done.emit(r, None)

    def _run_abandonable(self):
        """``fn`` on a daemon thread, waited for in ``ABANDON_POLL_S`` slices until it returns or cancel() is
        called.  The daemon thread only sees plain Python objects (never this QThread, which may be deleted
        while the call still hangs)."""
        fn, stopped, ended, box = self._fn, threading.Event(), threading.Event(), {}

        def call():
            try:
                box["r"] = fn(stopped.is_set)
            except Exception as e:  # noqa: BLE001 - handed to run()
                box["e"] = e
            finally:
                ended.set()

        threading.Thread(target=call, name="FnWorker-abandonable", daemon=True).start()
        while not ended.wait(ABANDON_POLL_S):
            if self._cancel:
                stopped.set()                 # a function that polls stop() may still end on its own
                raise _Abandoned
        if "e" in box:
            raise box["e"]
        return box.get("r")


__all__ = ["FnWorker", "release", "disconnect_all", "orphans", "wait_orphans", "cancel_orphans", "EXIT_WAIT_MS"]
