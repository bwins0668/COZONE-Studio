"""Runtime scheduling policy and accepted local-wait values; no disk IO."""

from dataclasses import asdict
import math

from .bandwidth_budget import BandwidthPool, BudgetConfig, FairStarts, MAX_GLOBAL_KB


class DownloadPolicy:
    def __init__(self):
        self.pool = BandwidthPool()
        self.fair = FairStarts()
        self.fair_enabled = self.yield_long_waits = False
        self.runs = {}

    def refresh(self, value, web_slots, limits):
        value = value if isinstance(value, dict) else {}
        cap = value.get("global_download_kb", 0)
        if type(cap) is not int or not 0 <= cap <= MAX_GLOBAL_KB:
            raise ValueError("global_download_kb")
        # The GUI producer publishes confirmed widths together with the cap.
        # Older standalone callers that omit them keep the legacy get_limits contract.
        slots = max(0, min(64, int(value.get("max_tasks", web_slots))))
        self.fair_enabled = value.get("fair_platform_start") is True
        self.yield_long_waits = value.get("yield_long_waits") is True
        return self.pool.request(BudgetConfig(cap * 1024, slots))

    def state(self):
        # Public UI contract is a Mapping; it never polls/stats/advances a setting.
        return asdict(self.pool.state())

    def reserve(self, state, run):
        lease = self.pool.reserve((state, state.spec, run["epoch"], run["token"]))
        if lease is not None:
            run.update(budget_lease=lease, budget_spawn_started=False, budget_spawn_resolved=False)
            self.runs[lease.token] = run
        return lease

    def release(self, run):
        lease = run.get("budget_lease")
        if lease is None or not run.get("finished"):
            return False
        proc = run.get("proc")
        reaped = bool(run.get("exited"))
        never = proc is None and (not run.get("budget_spawn_started") or run.get("budget_spawn_resolved"))
        if self.pool.release(lease, reaped=reaped, never_spawned=never):
            self.runs.pop(lease.token, None)
            return True
        return False

    def prune(self):
        # Scheduler thread only; retains removed rows/delayed Popen owners until their actual exit.
        for run in tuple(self.runs.values()):
            proc = run.get("proc")
            if proc is not None and not run.get("exited"):
                try:
                    code = proc.poll()
                except Exception:
                    continue
                if code is not None:
                    run["exited"], run["code"] = True, code
            if self.release(run) and run.get("exited"):
                run["proc"] = None


def local_bandwidth_wait(event):
    """Strict bounded wire; no platform/cooldown or status interpretation."""
    waiting, rate, seconds = event.get("waiting"), event.get("rate_bps"), event.get("wait_s")
    if type(waiting) is not bool or type(rate) is not int or not 1 <= rate <= 2_048_000_000:
        return None
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or not 0 <= seconds <= 3600:
        return None
    return dict(active=waiting, rate_bps=rate, wait_seconds=float(seconds))
