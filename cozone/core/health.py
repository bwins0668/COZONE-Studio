"""Daily platform health probe (平台健康探测).

Once a day each supported platform is probed with its public, login-free single-post link from
``core.probe_urls`` as a *dry-run* worker (``TaskOptions(dry_run=True, max_items=1)``): the worker
resolves the link and emits the usual events but writes no media.  The outcome per platform is

    {"ok": bool, "kind": ErrorKind value or None, "msg": short text, "at": epoch, "elapsed": seconds}

and the last :data:`HISTORY` runs are kept in ``%APPDATA%\\COZONE\\health.json`` (atomic write).

GUI-agnostic.  :class:`HealthStore` is the persistence + flip detection (ok -> failed, failed -> ok,
first-ever failure) + "notify once per platform per day" bookkeeping; :class:`HealthProbe` runs the
workers (at most :data:`PARALLEL` at a time, :data:`TIMEOUT` seconds each).  A platform the caller's
``can_start(platform)`` reports busy (a RUNNING task, a rate-limit cooldown) never holds up the others:
free platforms are probed first, the busy ones are re-checked afterwards for at most :data:`BUSY_WAIT`
seconds in total and recorded as ``skipped`` in health.json when they stay busy (soak F8).
:func:`due` is the schedule rule (first run ~2 min after start when the last run is older than 24 h,
then every 24 h; independent of the download window).  Probes never send cookies and only touch
public content; the worker writes into ``app_dir()/probe_tmp`` (deleted afterwards) in case an older
engine ignores ``dry_run``.  Each run's summary goes to the ``cozone.health`` logger (logs/app.log).

v0.16: the default list of a run is :data:`AUTO_PLATFORMS` - never a platform whose ``auto_probe`` is off in the
platform registry (Instagram: this network is rate-limited there); only a list that names it probes it (平台状态's
「探测一次」).  The GUI passes 「我使用的平台」 for the daily run (``Settings.probe_scope``).
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Optional

from . import platforms as _registry
from .errors import ErrorKind, kind_from_event
from .models import PLATFORM_LABELS, Platform, TaskOptions, TaskSpec
from .probe_urls import PLATFORMS, PROBE_SINGLE
from .settings import app_dir, atomic_write_text

_log = logging.getLogger("cozone.health")

TIMEOUT = 60.0            # seconds per platform probe (worker killed afterwards)
PARALLEL = 2              # probes running at the same time
INTERVAL = 24 * 3600      # a run is due when the last one is older than this
START_DELAY = 120.0       # seconds after GUI start before the first automatic run
HISTORY = 7               # runs kept in health.json
BUSY_WAIT = 120.0         # max seconds (per run, all busy platforms together) to wait for busy platforms
BUSY_POLL = 1.0
# v0.16: what a run probes when nobody names the platforms (every probe link but the ones never probed on their own)
AUTO_PLATFORMS = tuple(p for p in PLATFORMS if not _registry.is_known(p) or _registry.info(p).auto_probe)

KIND_TEXT = {
    ErrorKind.RATE_LIMITED.value: "限流",
    ErrorKind.NEED_LOGIN.value: "需要登录",
    ErrorKind.NEED_VERIFY.value: "需要验证",
    ErrorKind.UNSUPPORTED.value: "当前版本不支持",
    ErrorKind.PERMANENT.value: "可能改版",
    ErrorKind.TRANSIENT.value: "可能改版",
    ErrorKind.INCOMPLETE.value: "列表不完整",
    ErrorKind.LOCAL.value: "本机问题",
}
KIND_HINT = {
    ErrorKind.RATE_LIMITED.value: "可能是平台改版或限流，建议稍后重试或更新内核",
    ErrorKind.NEED_LOGIN.value: "该平台目前匿名访问受限，可在工具栏「登录」里登录后使用",
    ErrorKind.NEED_VERIFY.value: "该平台要求人工验证（滑块 / 验证码），请在「登录」里打开该平台完成验证后再试",
    ErrorKind.UNSUPPORTED.value: "当前版本不支持该平台的这类链接，请使用完整版或等待更新",
    ErrorKind.LOCAL.value: "这是本机的问题（网络不可用、代理没开或磁盘空间不足），不代表平台不可用",
}
DEFAULT_HINT = "可能是平台改版，建议更新内核；如使用代理请检查代理是否正常"
# v0.9: a probe failing because its *link* went bad says nothing about the platform.  小红书 opens a note only
# with the share link's xsec_token, and those tokens expire after ~6-9 weeks (core/probe_urls.py): such a
# result is left out of the run (no 「探针失败」 notice, the previous result stays) and logged instead.
LINK_EXPIRED_MARKERS: dict[str, tuple[str, ...]] = {"xiaohongshu": ("xsec_token",)}
LINK_EXPIRED_LOG = ("平台探测：{label} 的探测链接已失效（{msg}），本轮不计结果；"
                    "这不代表{label}不可用，需要换一条新的探测链接")


def health_file() -> Path:
    return app_dir() / "health.json"


def probe_dir() -> Path:
    """Scratch download root for probes (an engine that ignores ``dry_run`` would write here)."""
    return app_dir() / "probe_tmp"


def platform_label(p: str) -> str:
    try:
        return PLATFORM_LABELS[Platform(p)]
    except (ValueError, KeyError):
        return p


def kind_text(kind: Optional[str]) -> str:
    return KIND_TEXT.get(kind or "", "可能改版")


def failure_text(platform: str, result: "ProbeResult") -> str:
    """'抖音 探针失败（限流），可能是平台改版或限流，建议稍后重试或更新内核'"""
    k = result.kind or ""
    return f"{platform_label(platform)} 探针失败（{kind_text(k)}），{KIND_HINT.get(k, DEFAULT_HINT)}"


def recovery_text(platform: str) -> str:
    return f"{platform_label(platform)} 探针恢复正常，平台可用"


def link_expired(platform: str, result: Optional["ProbeResult"]) -> bool:
    """Whether a failed probe of ``platform`` failed because its probe link expired (:data:`LINK_EXPIRED_MARKERS`)."""
    if result is None or result.ok:
        return False
    msg = result.msg or ""
    return any(m in msg for m in LINK_EXPIRED_MARKERS.get(platform, ()))


@dataclass
class ProbeResult:
    ok: bool
    kind: Optional[str] = None       # ErrorKind value of the failure, None when ok
    msg: str = ""
    at: float = 0.0                  # unix time the probe finished
    elapsed: float = 0.0             # seconds the worker took

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "ProbeResult":
        d = d if isinstance(d, dict) else {}
        kind = d.get("kind")
        return cls(ok=bool(d.get("ok", False)), kind=str(kind) if kind else None, msg=str(d.get("msg") or "")[:300],
                   at=_f(d.get("at")), elapsed=_f(d.get("elapsed")))


def _f(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _local_failure(d: dict) -> bool:
    """A stored result that failed because of this machine (v0.12 kind ``local``)."""
    return isinstance(d, dict) and not d.get("ok") and d.get("kind") == ErrorKind.LOCAL.value


@dataclass
class Flip:
    platform: str
    state: str                       # "failed" (ok -> failed, or failed on the first ever probe) | "recovered"
    result: ProbeResult


# ====================================================================== schedule rule
def due(now: float, last_run: float, started_at: float, interval: float = INTERVAL,
        start_delay: float = START_DELAY) -> bool:
    """Whether an automatic run should start: the GUI has been up for ``start_delay`` seconds and the
    last run (0 = never) is older than ``interval``.  Pure function (tests inject the clock)."""
    if now - started_at < start_delay:
        return False
    last = _f(last_run)
    if last > now:            # clock set back / health.json copied from another machine: never block for days
        last = 0.0
    return now - last >= interval


# ====================================================================== persistence
class HealthStore:
    """health.json: ``{"runs": [{"at", "results": {platform: result}, "skipped": [platform, ...]}, ...],
    "notified": {platform: epoch}}`` (``skipped`` = platforms the run could not probe because they stayed
    busy; absent in files written by older versions)."""

    def __init__(self, path: Optional[Path] = None):
        self._path = path
        self.runs: list[dict] = []                 # oldest first, at most HISTORY
        self.notified: dict[str, float] = {}       # platform -> unix time of the last failure notice

    @property
    def path(self) -> Path:
        return self._path or health_file()

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "HealthStore":
        store = cls(path)
        f = store.path
        if f.exists():
            try:
                data = json.loads(f.read_text("utf-8-sig"))
                runs = data.get("runs") if isinstance(data, dict) else data
                for r in runs if isinstance(runs, list) else []:
                    if not isinstance(r, dict) or not isinstance(r.get("results"), dict):
                        continue
                    results = {}
                    for p, d in r["results"].items():
                        if not isinstance(d, dict):
                            continue
                        try:
                            results[str(p)] = ProbeResult.from_dict(d).to_dict()
                        except Exception:  # noqa: BLE001 - skip a broken entry
                            continue
                    skipped = [str(p) for p in r.get("skipped") or [] if isinstance(p, str)] \
                        if isinstance(r.get("skipped"), list) else []
                    store.runs.append({"at": _f(r.get("at")), "results": results, "skipped": skipped})
                if isinstance(data, dict) and isinstance(data.get("notified"), dict):
                    store.notified = {str(k): _f(v) for k, v in data["notified"].items()}
            except Exception:  # noqa: BLE001 - a corrupt file must not break start-up
                store.runs, store.notified = [], {}
            del store.runs[:-HISTORY]
        return store

    def save(self) -> None:
        try:
            atomic_write_text(self.path, json.dumps({"runs": self.runs[-HISTORY:], "notified": self.notified},
                                                    ensure_ascii=False, indent=1))
        except OSError:
            pass

    # ------------------------------------------------------------------ queries
    def last_run_at(self) -> float:
        return _f(self.runs[-1]["at"]) if self.runs else 0.0

    def latest(self) -> dict[str, ProbeResult]:
        """Newest result per platform (a run may have skipped a busy platform: older runs fill in)."""
        out: dict[str, ProbeResult] = {}
        for run in reversed(self.runs):
            for p, d in run["results"].items():
                if p not in out:
                    out[p] = ProbeResult.from_dict(d)
        return out

    def history(self, platform: str) -> list[ProbeResult]:
        """Results of ``platform``, oldest first."""
        return [ProbeResult.from_dict(r["results"][platform]) for r in self.runs if platform in r["results"]]

    def last_error(self, platform: str) -> str:
        """Message of the most recent *failed* probe of ``platform`` ('' when it never failed)."""
        for r in reversed(self.runs):
            d = r["results"].get(platform)
            if d and not d.get("ok"):
                return str(d.get("msg") or "")
        return ""

    def last_skipped(self) -> list[str]:
        """Platforms the most recent run skipped because they stayed busy ('有任务正在下载，本轮跳过')."""
        return list(self.runs[-1].get("skipped") or []) if self.runs else []

    # ------------------------------------------------------------------ updates
    def _baseline(self) -> dict[str, ProbeResult]:
        """``latest()`` without the failures of this machine (kind ``local``): what the flips compare with."""
        out: dict[str, ProbeResult] = {}
        for run in reversed(self.runs):
            for p, d in run["results"].items():
                if p not in out and not _local_failure(d):
                    out[p] = ProbeResult.from_dict(d)
        return out

    def add_run(self, results: dict[str, ProbeResult], now: Optional[float] = None,
                skipped: Optional[list[str]] = None) -> list[Flip]:
        """Record one run (any subset of platforms), persist, and return the state flips: a platform that
        was ok (or never probed) and failed now -> "failed"; one that failed before and is ok now ->
        "recovered".  A platform failing again stays silent.  ``skipped`` (platforms left out because they
        stayed busy, :attr:`HealthProbe.skipped`) is stored with the run; a run that probed nothing is not
        recorded (the next tick tries again).  v0.12: a failure of this machine (kind ``local``: network down, full
        disk) is recorded but says nothing about the platform: no flip, and the flips after it compare with the
        result before it."""
        now = time.time() if now is None else now
        before = self._baseline()
        flips: list[Flip] = []
        for p, r in results.items():
            if not r.ok and r.kind == ErrorKind.LOCAL.value:
                continue
            prev = before.get(p)
            if not r.ok and (prev is None or prev.ok):
                flips.append(Flip(p, "failed", r))
            elif r.ok and prev is not None and not prev.ok:
                flips.append(Flip(p, "recovered", r))
        if results:
            self.runs.append({"at": now, "results": {p: r.to_dict() for p, r in results.items()},
                              "skipped": [str(p) for p in (skipped or []) if p not in results]})
            del self.runs[:-HISTORY]
            self.save()
            _log.info("平台探测：%s%s", "，".join(
                f"{platform_label(p)} {'正常' if r.ok else '失败（' + kind_text(r.kind) + '）'}" for p, r in results.items()),
                ("；因忙跳过 " + "、".join(platform_label(p) for p in self.runs[-1]["skipped"])) if self.runs[-1]["skipped"] else "")
            for f in flips:
                _log.warning("平台探测：%s", failure_text(f.platform, f.result) if f.state == "failed"
                             else recovery_text(f.platform))
        return flips

    def should_notify(self, platform: str, now: Optional[float] = None) -> bool:
        """At most one failure notice per platform per local calendar day."""
        now = time.time() if now is None else now
        last = self.notified.get(platform, 0.0)
        return not last or time.localtime(last)[:3] != time.localtime(now)[:3]

    def mark_notified(self, platform: str, now: Optional[float] = None) -> None:
        self.notified[platform] = time.time() if now is None else now
        self.save()


# ====================================================================== running probes
def probe_spec(platform: str, url: Optional[str] = None, proxy: Optional[str] = None,
               out_dir: Optional[str] = None) -> TaskSpec:
    """TaskSpec of one probe: dry run, one item, no cookies (public content only)."""
    return TaskSpec(url=url or PROBE_SINGLE[platform], platform=platform, kind="single",
                    out_dir=out_dir or str(probe_dir()), cookies=None, proxy=proxy,
                    options=TaskOptions(max_items=1, file_workers=1, chunks=1, sleep=0.0, timeout=30.0,
                                        dry_run=True))


def run_probe(spec: TaskSpec, timeout: float = TIMEOUT, job=None,
              on_proc: Optional[Callable[[object], None]] = None) -> ProbeResult:
    """Run one dry-run worker for ``spec`` and turn its events into a :class:`ProbeResult`.

    ok = at least one ``file`` event with status ok and no ``error`` event.  The worker is killed after
    ``timeout`` seconds (-> transient "超时").  ``on_proc(proc)`` lets the caller remember the process
    so it can be killed on cancel."""
    from . import scheduler as _sched          # late import: scheduler imports nothing from here

    t0 = time.monotonic()
    files = 0
    err_kind: Optional[ErrorKind] = None
    err_msg = ""
    last_log_err = ""
    timed_out = threading.Event()
    proc = None
    try:
        proc = _sched.spawn_worker(job)
        if on_proc is not None:
            on_proc(proc)

        def _timeout():
            timed_out.set()
            _sched.kill_tree(proc)

        timer = threading.Timer(timeout, _timeout)
        timer.daemon = True
        timer.start()
        try:
            _sched.feed_spec(proc, spec)
            for ev in _sched.iter_events(proc):
                t = ev.get("t")
                if t == "file":
                    if ev.get("status") == "ok":
                        files += 1
                    elif ev.get("status") == "fail" and not err_msg:
                        last_log_err = str(ev.get("msg") or "")[:200]
                elif t == "error":
                    err_kind = kind_from_event(ev)
                    err_msg = str(ev.get("msg") or "").splitlines()[0][:200] if ev.get("msg") else err_kind.value
                elif t == "log" and ev.get("level") == "error":
                    last_log_err = str(ev.get("msg") or "").splitlines()[-1][:200]
            proc.wait()
        finally:
            timer.cancel()
    except Exception as e:  # noqa: BLE001 - a probe that cannot even start is a transient failure
        err_kind, err_msg = ErrorKind.TRANSIENT, f"无法启动探测进程: {e}"[:200]
    elapsed = time.monotonic() - t0
    if timed_out.is_set():
        return ProbeResult(False, ErrorKind.TRANSIENT.value, f"超时（{int(timeout)} 秒无结果）", time.time(), elapsed)
    if err_kind is not None:
        return ProbeResult(False, err_kind.value, err_msg or err_kind.value, time.time(), elapsed)
    if files <= 0:
        return ProbeResult(False, ErrorKind.PERMANENT.value, "没有解析到任何文件" + (f"：{last_log_err}" if last_log_err else ""),
                           time.time(), elapsed)
    return ProbeResult(True, None, f"解析到 {files} 个文件", time.time(), elapsed)


class HealthProbe:
    """Probe several platforms (``PARALLEL`` at a time), honouring ``can_start(platform)``.

    ``can_start`` returns False while the platform must not be probed (RUNNING tasks of that platform,
    rate-limit cooldown).  Busy platforms go to the back: every free platform is probed first, then the busy
    ones are re-checked every ``BUSY_POLL`` seconds for at most ``busy_wait`` seconds *in total* and probed
    as soon as they are free; the ones still busy at the deadline end up in :attr:`skipped` (no result).
    ``cancel()`` kills the running workers and stops waiting; a probe cut off by ``cancel()`` yields no
    result either (it is neither a failure nor "skipped").

    ``proxy`` is either one proxy URL (or None) for every platform, or a callable
    ``platform -> Optional[str]`` -- pass ``Settings.proxy_for`` so the probes follow the per-platform
    proxy policy (直连 / 跟随全局 / 自定义) exactly like real tasks do."""

    def __init__(self, proxy: Optional[str | Callable[[str], Optional[str]]] = None,
                 can_start: Optional[Callable[[str], bool]] = None,
                 urls: Optional[dict[str, str]] = None, timeout: float = TIMEOUT, parallel: int = PARALLEL,
                 busy_wait: float = BUSY_WAIT, job=None, out_dir: Optional[str] = None,
                 runner: Callable[..., ProbeResult] = run_probe):
        self.proxy = proxy
        self.can_start = can_start or (lambda p: True)
        self.urls = dict(urls or PROBE_SINGLE)
        self.timeout = float(timeout)
        self.parallel = max(1, int(parallel))
        self.busy_wait = float(busy_wait)
        self.job = job
        self.out_dir = out_dir                 # parent scratch root (default probe_dir()); each run gets a sub-dir
        self._run_dir: Optional[Path] = None   # probe_tmp/<run-id>/ of the run in progress
        self.runner = runner
        self.skipped: list[str] = []
        self.link_expired: list[str] = []      # platforms whose probe link went bad this run (no result)
        self._procs: list = []
        self._lock = threading.Lock()
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()
        from . import scheduler as _sched

        with self._lock:
            procs = list(self._procs)
        for p in procs:
            try:
                if p.poll() is None:
                    _sched.kill_tree(p)
            except Exception:  # noqa: BLE001
                pass

    def _remember(self, proc) -> None:
        with self._lock:
            self._procs.append(proc)

    def proxy_for(self, platform: str) -> Optional[str]:
        """The proxy a probe of ``platform`` uses (a failing policy callable means: direct)."""
        if callable(self.proxy):
            try:
                p = self.proxy(platform)
            except Exception:  # noqa: BLE001 - a broken policy must not stop the probe
                return None
            return str(p) if p else None
        return self.proxy or None

    def _free(self, platform: str) -> bool:
        try:
            return bool(self.can_start(platform))
        except Exception:  # noqa: BLE001 - a broken hook must not block the probe
            return True

    def _one(self, platform: str) -> Optional[ProbeResult]:
        """Probe one platform now.  None when the run was cancelled (before or during the worker): a killed
        worker reports "no files", which is not a platform failure (H2)."""
        if self._cancel.is_set():
            return None
        out = str(self._run_dir) if self._run_dir is not None else self.out_dir
        spec = probe_spec(platform, self.urls.get(platform), self.proxy_for(platform), out)
        r = self.runner(spec, timeout=self.timeout, job=self.job, on_proc=self._remember)
        if self._cancel.is_set():
            return None
        if link_expired(platform, r):
            with self._lock:
                self.link_expired.append(platform)
            _log.warning(LINK_EXPIRED_LOG.format(label=platform_label(platform), msg=(r.msg or "")[:80]))
            return None
        return r

    def run(self, platforms: Optional[list[str]] = None,
            progress: Optional[Callable[[str, Optional[ProbeResult]], None]] = None) -> dict[str, ProbeResult]:
        """Blocking: probe ``platforms`` (default: :data:`AUTO_PLATFORMS`, every one with a probe link except
        Instagram; an empty list probes nothing) and return the results of the platforms that were actually probed.
        ``progress(platform, result_or_None)`` is called per platform from worker threads (None = skipped because
        busy); platforms cut off by ``cancel()`` are reported neither way."""
        plats = [p for p in (list(AUTO_PLATFORMS) if platforms is None else platforms) if p in self.urls]
        results: dict[str, ProbeResult] = {}
        self.skipped = []
        self.link_expired = []
        out_dir = Path(self.out_dir) if self.out_dir else probe_dir()
        # one fresh sub-directory per run (audit2 C5): the maintenance cleanup can tell a live run's directory
        # from a stale leftover, and two runs never delete each other's files
        self._run_dir = out_dir / new_run_id()
        try:
            self._run_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

        def report(p: str, r: Optional[ProbeResult], skipped: bool) -> None:
            with self._lock:
                if r is not None:
                    results[p] = r
                elif skipped:
                    self.skipped.append(p)
            if progress is not None and (r is not None or skipped):
                try:
                    progress(p, r)
                except Exception:  # noqa: BLE001
                    pass

        def work(p: str) -> None:
            try:
                r = self._one(p)
            except Exception as e:  # noqa: BLE001
                r = ProbeResult(False, ErrorKind.TRANSIENT.value, f"探测异常: {e}"[:200], time.time(), 0.0)
            report(p, r, skipped=False)

        t0 = time.monotonic()
        with ThreadPoolExecutor(max_workers=self.parallel, thread_name_prefix="og-probe") as ex:
            # pass 1: everything that is free right now; busy platforms are deferred, not waited for
            deferred = [p for p in plats if not self._free(p)]
            futures = [ex.submit(work, p) for p in plats if p not in deferred]
            # pass 2: re-check the deferred ones until they are free or the (shared) busy budget is spent
            deadline = time.monotonic() + self.busy_wait
            while deferred and not self._cancel.is_set():
                still = []
                for p in deferred:
                    if self._free(p):
                        futures.append(ex.submit(work, p))
                    else:
                        still.append(p)
                deferred = still
                if not deferred or time.monotonic() >= deadline:
                    break
                self._cancel.wait(BUSY_POLL)
            for p in deferred:
                report(p, None, skipped=not self._cancel.is_set())
            for f in futures:
                f.result()
        cleanup_probe_dir(self._run_dir, parent=out_dir)
        self._run_dir = None
        _log.info("探测结束：%d 个平台有结果，%d 个因忙跳过%s，用时 %.0f 秒", len(results), len(self.skipped),
                  "（已取消）" if self._cancel.is_set() else "", time.monotonic() - t0)
        return results


_run_seq = 0
_run_seq_lock = threading.Lock()


def new_run_id() -> str:
    """Name of one probe run's scratch sub-directory: ``run-<epoch ms>-<pid>-<n>`` (unique within and across
    processes, sortable by start time)."""
    global _run_seq
    with _run_seq_lock:
        _run_seq += 1
        n = _run_seq
    return f"run-{int(time.time() * 1000)}-{os.getpid()}-{n}"


def cleanup_probe_dir(path: Optional[Path] = None, parent: Optional[Path] = None) -> None:
    """Remove whatever a probe may have written (an engine that ignored ``dry_run``).

    With no argument the whole ``probe_tmp`` root goes (start-up: leftovers of a run a crash interrupted);
    a run passes its own ``probe_tmp/<run-id>/`` so another run's directory is left alone, plus ``parent``
    to drop the root again once it is empty."""
    p = Path(path) if path else probe_dir()
    try:
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
    except Exception:  # noqa: BLE001
        pass
    if parent is not None:
        try:
            Path(parent).rmdir()           # only succeeds when no other run's directory is left inside
        except OSError:
            pass


__all__ = ["ProbeResult", "Flip", "HealthStore", "HealthProbe", "due", "run_probe", "probe_spec",
           "failure_text", "recovery_text", "kind_text", "platform_label", "health_file", "probe_dir",
           "cleanup_probe_dir", "new_run_id", "TIMEOUT", "PARALLEL", "INTERVAL", "START_DELAY", "HISTORY"]
