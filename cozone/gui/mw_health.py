"""MainWindow part 5: the daily platform health probe (core/health.py) — timer, QThread and dialog.

Split out of ``gui/main_window.py``: ``_health_tick`` decides when the probe is due, ``_start_health_probe``
runs it in a :class:`HealthWorker`, ``_on_health_done`` persists the results and raises the flip notices, and
``_open_health`` shows the 平台状态 dialog.

v0.16: the daily run probes ``_probe_platforms()`` (mw_safety: 「我使用的平台」 by default, ``Settings.probe_scope``)
and never Instagram; nothing in use means no run.  平台状态's 「探测一次」 may probe Instagram.
"""
from __future__ import annotations

import time
import warnings

from PySide6.QtCore import QCoreApplication, QThread, Qt

from ..core import health as H
from ..core import task_state
from .health_dialog import HealthDialog, HealthWorker

HEALTH_TICK_MS = 60_000           # how often the daily platform health probe is considered
HEALTH_TIP = "平台状态：每天自动探测各平台是否可用，也可以立即探测"
SHUTDOWN_PROBE_WAIT_MS = 8000     # _shutdown waits this long for a cancelled probe before orphaning its thread
DAILY_SECONDS = 24 * 3600         # v0.12: engine update check + prune_logs while the program keeps running

# QThreads that outlive the window that started them (a probe that did not stop within the shutdown wait):
# a QThread must never be destroyed while running, so they are held here until they finish.  HealthWorkers
# are created without a parent for the same reason (a parented one dies with the window).
_ORPHANS: set = set()


def orphan_thread(t: QThread) -> None:
    """Detach ``t`` from its owner and keep it alive until it has finished (then delete it)."""
    for name in ("results_ready", "progress"):
        sig = getattr(t, name, None)
        if sig is not None:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")      # "Failed to disconnect" when nothing was connected
                    sig.disconnect()
            except (RuntimeError, TypeError):
                pass
    try:
        t.setParent(None)
    except RuntimeError:
        return
    _ORPHANS.add(t)
    t.finished.connect(lambda t=t: (_ORPHANS.discard(t), t.deleteLater()))


def drain_orphans(timeout_ms: int = 10_000) -> bool:
    """Wait (pumping events) for the orphaned threads to end; called once the event loop has returned, so the
    interpreter never tears down a running QThread.  False when some thread is still running afterwards."""
    deadline = time.monotonic() + timeout_ms / 1000.0
    while _ORPHANS and time.monotonic() < deadline:
        for t in list(_ORPHANS):
            try:
                if not t.isRunning():
                    _ORPHANS.discard(t)
            except RuntimeError:
                _ORPHANS.discard(t)
        QCoreApplication.processEvents()
        time.sleep(0.02)
    return not _ORPHANS


class HealthMixin:
    """Schedules and runs the platform probe; owns ``self.health`` (store), ``_health_thread`` and ``_health_dlg``."""

    # ================================================================ platform health probe (core/health.py)
    def _health_tick(self, now: float | None = None) -> bool:
        """Every minute: start the daily probe when it is due (~2 min after start if the last run is older
        than 24 h, then every 24 h).  Independent of the download window.  Returns True when a run started.
        v0.16: only the platforms of ``_probe_platforms()`` (the probe scope of 设置; never Instagram)."""
        if self.s.probe_scope() == "off" or self._health_running():
            return False
        now = time.time() if now is None else now
        if not H.due(now, self.health.last_run_at(), self._started_at):
            return False
        plats = self._probe_platforms()
        if not plats:
            return False
        return self._start_health_probe(plats)

    def _daily_tick(self, now: float | None = None) -> bool:
        """Every minute (v0.12): once 24 h after the last time (start-up does both), the engine update check
        (``_start_update_check``, which honours 检查更新) and ``prune_logs``.  Returns True when they ran.
        v0.13: also the day's snapshot of ★ / 标签 / 新 / 下载时间 (``core.userdata.daily``: once a calendar day, the
        first tick of the day; nothing while there is nothing to keep)."""
        if now is None:
            clock = getattr(self, "_now", None)            # (the window's clock: tests use a fake one)
            now = clock() if callable(clock) else time.time()
        try:                                            # v0.13 收藏不怕丢: one snapshot of ★ / 标签 / 新 a day
            from ..core import userdata

            userdata.daily(getattr(self, "library", None), now, root=str(getattr(self.s, "out_dir", "") or ""))
        except Exception:  # noqa: BLE001 - never break the timer
            pass
        last = getattr(self, "_daily_at", None)
        if last is None or now < last:                  # (the clock was set back: start counting again)
            self._daily_at = now
            return False
        if now - last < DAILY_SECONDS:
            return False
        self._daily_at = now
        try:
            self._start_update_check()
        except Exception:  # noqa: BLE001 - never break the timer
            pass
        try:
            self._prune_thread = task_state.prune_logs_async()     # (v0.17: in a thread, never on the GUI thread)
        except Exception:  # noqa: BLE001
            pass
        return True

    def _health_running(self) -> bool:
        t = self._health_thread
        try:
            return t is not None and t.isRunning()
        except RuntimeError:                      # the QThread was already deleted
            self._health_thread = None
            return False

    def _health_finished(self, t: HealthWorker) -> None:
        """QThread.finished (GUI thread): release ``t`` (results were delivered by results_ready).  Only the
        current thread is forgotten: a newer run may already have started before this queued slot ran."""
        try:
            t.deleteLater()
        except RuntimeError:
            pass
        if self._health_thread is t:
            self._health_thread = None
            if self._health_dlg is not None:
                self._health_dlg.set_running(False)      # the thread is really gone now: re-enable 立即探测

    def _health_can_start(self, platform: str) -> bool:
        """Probe hook (worker thread): never while a task of that platform runs or the platform cools down."""
        if platform in self.sched.running_platforms():
            return False
        return not self.sched.cooldown_text(platform)

    def _make_health_probe(self, busy_wait: float = H.BUSY_WAIT) -> H.HealthProbe:
        # a callable: probes follow the per-platform proxy policy exactly like real tasks
        return H.HealthProbe(proxy=self.s.proxy_for, can_start=self._health_can_start,
                             job=self.sched._job, busy_wait=busy_wait)

    def _start_health_probe(self, platforms: list[str] | None = None, busy_wait: float = H.BUSY_WAIT) -> bool:
        """Run the probe in a QThread (UI stays responsive).  False when one is already running.  ``platforms``:
        None = the probe's default list (never Instagram), an empty list = nothing to do (False)."""
        if self._health_running():
            return False
        if platforms is not None and not list(platforms):
            return False
        # no parent: the window must be able to go away while a slow probe still winds down (see orphan_thread)
        t = HealthWorker(self._make_health_probe(busy_wait), platforms, None)
        t.results_ready.connect(self._on_health_done, Qt.QueuedConnection)
        t.progress.connect(self._on_health_progress, Qt.QueuedConnection)
        t.finished.connect(lambda t=t: self._health_finished(t), Qt.QueuedConnection)
        self._health_thread = t
        t.start()
        if self._health_dlg is not None:
            self._health_dlg.set_running(True)
        return True

    def _on_health_progress(self, platform: str, result) -> None:
        if self._health_dlg is not None:
            self._health_dlg.on_progress(platform, result)

    def _on_health_done(self, results, now: float | None = None) -> None:
        """Results of one run (GUI thread): persist, detect flips and notify once per platform per day."""
        now = time.time() if now is None else now
        results = results if isinstance(results, dict) else {}
        self._cool_probed(results)
        # platforms the run could not probe because a task of theirs kept running (HealthProbe.skipped)
        skipped = list(getattr(getattr(self._health_thread, "probe", None), "skipped", []) or [])
        try:
            flips = self.health.add_run(results, now, skipped=skipped)
        except TypeError:                                 # an older HealthStore without the keyword
            try:
                flips = self.health.add_run(results, now)
            except Exception:  # noqa: BLE001
                flips = []
        except Exception:  # noqa: BLE001 - bookkeeping must never break the UI
            flips = []
        for f in flips:
            if f.state == "failed":
                if not self.health.should_notify(f.platform, now):
                    continue
                self.health.mark_notified(f.platform, now)
                # a tray balloon only when nobody can see the notice bar
                self.notify(H.failure_text(f.platform, f.result), title="平台探测", level="warn",
                            tray=not self.isVisible())
            else:
                self.notify(H.recovery_text(f.platform), title="平台探测", timeout_ms=15000)
        if self._health_dlg is not None:
            self._health_dlg.refresh()
            self._health_dlg.set_running(False)

    def _cool_probed(self, results: dict) -> None:
        """v0.14 review (youtube-7): a probe a platform with a shortest cooldown (``scheduler.RATE_MIN_COOLDOWN``:
        YouTube's hour) rate-limited cools that platform down as a task would - the next queued task would ask at once.
        Every other platform's probe sets no cooldown (as in v0.13)."""
        from ..core.errors import ErrorKind
        from ..core.scheduler import RATE_MIN_COOLDOWN

        for p, r in results.items():
            secs = RATE_MIN_COOLDOWN.get(p)
            if not secs or getattr(r, "ok", True) or getattr(r, "kind", None) != ErrorKind.RATE_LIMITED.value:
                continue
            try:
                self.sched.cool_down(p, secs, "平台探测被限流")
            except Exception:  # noqa: BLE001 - bookkeeping must never break the UI
                pass

    def _open_health(self):
        if self._health_dlg is None:
            self._health_dlg = HealthDialog(
                self.health, lambda platforms=None: self._start_health_probe(platforms, busy_wait=30.0),
                self._health_running, self)
            self._health_dlg.finished.connect(self._health_closed)
        else:
            self._health_dlg.refresh()
        self._health_dlg.show()
        self._health_dlg.raise_()
        self._health_dlg.activateWindow()
        return self._health_dlg

    def _health_closed(self, *_):
        if self._health_dlg is not None:
            self._health_dlg.deleteLater()
            self._health_dlg = None
