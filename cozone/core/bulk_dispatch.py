"""Bounded bridge from the durable bulk queue to the existing scheduler.

Only a small window becomes TaskState objects.  Database work happens on this
bridge's thread, never in a Qt timer or in a scheduler callback.

v0.16 (contracts C8-C10): the bridge never takes the scheduler's lock.  It reads a task through ``task_snapshot``, the
links in use through ``unfinished_url_keys``, and takes rows that wait in the queue back with ``unload_queued`` (a clean
snapshot: queued again as it was, no 「上次中断」, no full scan).  It claims fairly per platform: at most
``resident_cap`` rows of a platform are resident, platforms that ``Scheduler.platform_states`` blocks (paused, held for
a verification, cooling down, resting, outside the download window) are not claimed and their waiting rows go back to
pending - so do the rows 暂停本平台 paused (they go on with the platform, never as rows the user paused).  A paced
platform (``pacing``: a gap between two bulk starts, a daily cap) gets its next row only when its gap since the last
bulk start passed and none of its rows waits to start.  The breaker holds one platform of one batch
after ``breaker`` equal final refusals in a row without a success between.  Rows are admitted as PRIORITY_BULK: manual
tasks and automatic subscription updates start first.

v0.17: what the pacing, the breaker and the 「批次完成」 notice know survives a restart (the queue's v0.17 tables, read
back in ``_prepare``: the last paced start and its gap per platform, the runs of refusals, the batches told), and
取消 / 移除 / 重试失败 run chunk by chunk between the passes (``OP_SLICE_SECONDS`` of chunks per pass), with a progress
event ``{"op": {"batch_id", "op", "done", "total", "finished"}}`` at least once a second; an operation a killed
program left unfinished goes on at the next start.  The dispatcher thread keeps one database connection.
"""
from __future__ import annotations

import logging
import queue
import random
import sqlite3
import threading
import time
import uuid
from dataclasses import replace
from typing import Callable, Iterable

from . import sites
from .bulk_control import BatchControlIntent, BatchOperation, ControlStaleError
from .models import TaskSpec
from .router import safe_classify
from .platforms import keys as _registry_keys
from .platforms import label as _platform_label
from .task_state import (CANCELED, DONE, FAILED, NEED_LOGIN, NEED_VERIFY, PAUSED, PRIORITY_BULK,
                         QUEUED, RUNNING, TaskState)

WINDOW_SIZE = 200
CLAIM_SIZE = 25
CHECKPOINT_SECONDS = 3.0
SUMMARY_SECONDS = 1.0           # at most one summary event a second (Bridge.bulk_summary)
RETRY_CLAIM_SECONDS = 2.0       # ready rows but none claimable now (a blocked platform, a pacing gap): look again then
STATUS_SECONDS = 2.0            # a batch's status is read again this often (actions of this thread drop it at once)
QUICK_SECONDS = 2.0             # a row admitted this recently: the pass runs 20 times a second (its start is near)
ERROR_LOG_SECONDS = 60.0        # the same failure is logged once a minute
OP_SLICE_SECONDS = 0.15         # v0.17: chunks of a cancel / delete / retry per pass (then settle and claim)
OP_EVENT_SECONDS = 0.5          # v0.17: a progress event of a running operation at most this often
DEFAULT_BREAKER = 5
# Scheduler.platform_states blocks that keep a platform's bulk rows out of the main list ('full' does not: its rows
# simply wait for a free slot)
BLOCKING = ("paused", "held", "cooldown", "rest", "window")
TERMINAL = (DONE, FAILED, CANCELED, NEED_LOGIN, NEED_VERIFY)
REFUSAL_WORDS = {"need_login": "需要登录", "need_verify": "需要验证", "anon_refused": "匿名访问受限"}
_log = logging.getLogger(__name__)


def item_spec(item) -> TaskSpec:
    """Expand one batch's shared configuration, with the row's stable identity."""
    defaults = item.template.get("platforms", {}).get(item.platform, {})
    data = dict(defaults)
    data.update(url=item.url, platform=item.platform, kind=item.kind, id=item.task_id)
    data.setdefault("out_dir", "")
    return TaskSpec.from_dict(data)


def lane_key(item) -> str:
    return sites.rate_key(item.platform, item.url)


def lane_label(key: str) -> str:
    return key[len(sites.RATE_KEY_PREFIX):] if key.startswith(sites.RATE_KEY_PREFIX) else _platform_label(key)


def resident_cap(limit) -> int:
    """How many rows of one platform may be in the main list at once: max(4, 2 x its concurrency)."""
    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = 2
    return max(4, 2 * max(0, n))


def refusal_of(status: str, snapshot: dict | None) -> str:
    """The breaker's view of a final outcome: 'ok' (a success), a refusal class ('need_verify', 'anon_refused',
    'need_login') or '' (anything else: neither counts nor breaks a run of refusals)."""
    if status == DONE:
        return "ok"
    reason = str((snapshot or {}).get("error_reason") or "")
    if status == NEED_VERIFY or reason == "challenge":
        return "need_verify"
    if reason == "anon_refused":
        return "anon_refused"
    if status == NEED_LOGIN or reason == "login_expired":
        return "need_login"
    return ""


def _pace(value) -> tuple[float, float, int]:
    """(gap low, gap high, daily cap) of a ``pacing(platform)`` answer; (0, 0, 0) = not paced."""
    if not isinstance(value, dict):
        return 0.0, 0.0, 0
    try:
        lo, hi = (float(v) for v in value.get("gap_s") or (0, 0))
        cap = int(value.get("daily_cap") or 0)
    except (TypeError, ValueError):
        return 0.0, 0.0, 0
    lo, hi = max(0.0, lo), max(0.0, hi)
    return min(lo, hi), max(lo, hi), max(0, cap)


def _reason(exc: Exception) -> str:
    """A database failure in words the user understands."""
    text = str(exc) or type(exc).__name__
    low = text.lower()
    if isinstance(exc, sqlite3.Error):
        if "full" in low:
            return "磁盘已满，腾出空间后自动继续"
        if "locked" in low or "busy" in low:
            return "数据库被占用，稍后自动重试"
        if "malformed" in low or "not a database" in low:
            return "数据库文件已损坏"
    return text


OP_WORDS = {"cancel": "取消", "delete": "移除", "retry": "重试"}


def _day(now: float) -> str:
    """The local calendar day of a wall-clock time (bulk_daily)."""
    return time.strftime("%Y-%m-%d", time.localtime(now))


class BulkDispatcher:
    """``pacing(platform)`` -> {'gap_s': (low, high), 'daily_cap': n} or None (Settings.bulk_pacing_for), ``breaker()``
    -> equal refusals in a row that hold a platform of a batch (0 = never), ``startup_held`` = batches the start held
    before the hold column existed, ``on_summary(dict)`` = the counts for BulkSummary, ``clock`` = wall clock for the
    pacing and the daily counts (the scheduler's by default)."""

    def __init__(self, store, scheduler, *, window: int = WINDOW_SIZE,
                 chunk: int = CLAIM_SIZE, on_unloaded: Callable = lambda ids: None,
                 on_update: Callable = lambda event: None, on_summary: Callable = lambda counts: None,
                 pacing: Callable | None = None, breaker=DEFAULT_BREAKER, startup_held=(),
                 clock: Callable[[], float] | None = None, rng: random.Random | None = None):
        self.store, self.scheduler = store, scheduler
        self.window = max(1, int(window))
        self.chunk = min(self.window, max(1, int(chunk)))
        self.on_unloaded, self.on_update, self.on_summary = (self._guarded(on_unloaded), self._guarded(on_update),
                                                             self._guarded(on_summary))
        self.pacing = pacing or (lambda platform: None)
        self.breaker = breaker if callable(breaker) else (lambda n=int(breaker or 0): n)
        self.clock = clock or (lambda: float(getattr(self.scheduler, "clock", time.time)()))
        self._rng = rng or random.Random()
        self.resident: dict = {}
        self._finishing: dict = {}
        self._saved_status: dict = {}
        self._saved: dict = {}                   # task id -> the snapshot last written (unchanged ones are skipped)
        self._last_status: dict = {}             # task id -> status at the last pass
        self._paused_by_batch: set = set()
        self._paused_by_platform: dict = {}      # task id -> it never started (暂停本平台 paused it; it goes back)
        self._retry_after_settle: dict = {}      # task id -> platform (None: all) to retry once it settled
        self._cancel_requested: set = set()
        self._releasing: set = set()             # rows the user took out of the main list (C10 _bulk_release)
        self._waiting: dict = {}                 # task id -> platform: admitted, not started yet
        self._last_start: dict = {}              # platform -> clock() of its last bulk start
        self._gap: dict = {}                     # platform -> the gap drawn at that start
        self._daily: dict = {}                   # (platform, day) -> bulk starts (bulk_daily, cached)
        self._streak: dict = {}                  # (batch, platform) -> (refusal class, n in a row)
        self._held_pairs: set = set()            # (batch, platform) held (bulk_platform_holds)
        self._admitted: dict = {}                # task id -> monotonic time it was admitted (still waiting)
        self._statuses: dict = {}                # batch id -> (status, monotonic time read)
        self._pace_due: float | None = None      # seconds until the next pacing gap of a paced platform ends
        self._settled: dict = {}                 # task id -> batch of the rows this pass settled
        self._told_done: set = set()             # batches whose end was told
        self._startup_held = set(startup_held or ())
        self._ops: dict = {}                     # v0.17: batch id -> the state of its chunked operation (begin_op)
        self._queued_retries: dict[str, list[str]] = {}
        self._op_event_at: dict = {}             # batch id -> monotonic time of its last progress event
        self._prepared = False
        self._actions: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._checkpoint_at = 0.0
        self._claim_at = 0.0                     # monotonic time before which no claim is tried
        self._idle = False                       # no ready batch has rows: no claim until woken
        self._summary_at = -SUMMARY_SECONDS
        self._summary_dirty = True
        self._db_summary: dict | None = None
        self._last_summary: dict | None = None
        self._error_text, self._error_at = "", 0.0
        self._recovery_seen = ""
        self._ids_lock = threading.Lock()
        self._ids: frozenset = frozenset()
        self._keys: frozenset = frozenset()
        self._batch_ids: dict[str, frozenset] = {}
        self._session_epoch = uuid.uuid4().hex
        self._control_lock = threading.RLock()
        self._control_history: dict[str, BatchOperation] = {}
        self._controlled_ops: dict[str, tuple[BatchControlIntent, dict, tuple | None]] = {}
        self._control_pending = 0
        self._control_stop_pending: set[str] = set()
        self._control_hold_refresh: set[tuple[str, str]] = set()

    @property
    def session_epoch(self) -> str:
        return self._session_epoch

    def control_context(self) -> tuple[str, int]:
        """Memory only; no connection/stat/guard calls on the GUI thread."""
        return self._session_epoch, self.store._generation

    def operation_snapshot(self, batch_ids=None) -> tuple[BatchOperation, ...]:
        wanted = None if batch_ids is None else frozenset(batch_ids)
        with self._control_lock:
            return tuple(v for v in self._control_history.values()
                         if wanted is None or v.intent.batch_id in wanted)

    def _control_observe(self, value: BatchOperation) -> BatchOperation:
        value = replace(value, reason=value.reason[:500], batch_name=value.batch_name[:512])
        with self._control_lock:
            if self._control_history.get(value.intent.operation_id) == value:
                return value
            self._control_history[value.intent.operation_id] = value
            while len(self._control_history) > 128:
                key = next((k for k, v in self._control_history.items() if v.finished), None)
                if key is None:
                    break
                del self._control_history[key]
        try:
            self.on_update({'control': value})
        except Exception:  # a detached UI cannot undo an accepted database operation
            _log.exception('批量操作结果已记录，界面通知失败')
        return value

    def submit_control(self, intent: BatchControlIntent) -> BatchOperation:
        if not isinstance(intent, BatchControlIntent):
            raise TypeError('expected BatchControlIntent')
        with self._control_lock:
            old = self._control_history.get(intent.operation_id)
            if old is not None:
                return old if old.intent == intent else BatchOperation(intent, 'stale', 'completed', reason='操作标识已使用')
            if (self._stop.is_set() or intent.session_epoch != self.session_epoch
                    or intent.store_generation != self.store._generation):
                return BatchOperation(intent, 'stale', 'completed', reason='队列已关闭或换代')
            if intent.platform is not None and intent.platform not in _registry_keys() and not (
                    intent.platform.startswith(sites.RATE_KEY_PREFIX) and
                    sites.registrable_domain(intent.platform[len(sites.RATE_KEY_PREFIX):]) ==
                    intent.platform[len(sites.RATE_KEY_PREFIX):]):
                return BatchOperation(intent, 'failed', 'completed', reason='平台范围无效')
            if self._control_pending >= 64 or sum(not v.finished for v in self._control_history.values()) >= 64:
                return BatchOperation(intent, 'failed', 'completed', reason='后台操作繁忙，请稍后重试')
            observation = BatchOperation(intent, 'requested', 'queued', reason='请求已提交，尚未执行')
            self._control_history[intent.operation_id] = observation
            self._control_pending += 1
            self._actions.put((intent.batch_id, '_control', None, intent))
        self.wake()
        return observation

    def stop_retry_remaining(self, operation_id: str, session_epoch: str) -> BatchOperation:
        with self._control_lock:
            old = self._control_history.get(operation_id)
            if old is None:
                raise ValueError('找不到本次操作')
            if session_epoch != self.session_epoch or old.intent.store_generation != self.store._generation:
                return replace(old, outcome='stale', phase='completed', reason='操作已换代')
            if old.finished:
                return replace(old, outcome='skipped', reason='已经结束，无剩余可停止')
            if old.intent.action != 'retry':
                return replace(old, outcome='skipped', phase='completed', reason='此操作不能停止剩余重试')
            if operation_id in self._control_stop_pending:
                return replace(old, outcome='requested', reason='停止请求已提交，尚未生效')
            if self._control_pending >= 64:
                return replace(old, outcome='failed', reason='后台操作繁忙，请稍后重试')
            self._control_pending += 1
            self._control_stop_pending.add(operation_id)
            self._actions.put((old.intent.batch_id, '_stop_control', None, old.intent))
        self.wake()
        return replace(old, outcome='requested', reason='停止请求已提交，尚未生效')

    def _apply_control(self, intent: BatchControlIntent, stop: bool = False) -> None:
        with self._control_lock:
            self._control_pending -= 1
            if stop:
                self._control_stop_pending.discard(intent.operation_id)
            old = self._control_history[intent.operation_id]
        if old.finished:
            return
        if intent.session_epoch != self.session_epoch or intent.store_generation != self.store._generation:
            self._control_observe(replace(old, outcome='stale', phase='completed', reason='队列已换代'))
            return
        try:
            if stop:
                controlled = self._controlled_ops.get(intent.batch_id)
                if controlled is None or controlled[0] != intent or self._ops.get(intent.batch_id) is not controlled[1]:
                    self._control_observe(replace(old, outcome='skipped', phase='completed', reason='原重试已经结束或被替换'))
                    return
                _, state, identity = controlled
                if not self.store.stop_control_retry(state, intent.store_generation, identity):
                    self._finish_stale_control(old, '批次或重试断点已变化；停止未生效')
                    return
                self._ops.pop(intent.batch_id)
                self._controlled_ops.pop(intent.batch_id)
                self._statuses.pop(intent.batch_id, None)
                self._summary_dirty = True
                self._control_observe(replace(old, outcome='applied', phase='stopped', done=state['done'],
                                              reason='剩余重试已停止，本批已暂停；已提交部分保留'))
                return
            batch = self.store.get_batch(intent.batch_id)
            if batch is None:
                self._control_observe(replace(old, outcome='stale', phase='completed', reason='批次已移除'))
                return
            old = replace(old, batch_name=str(batch.get('name') or '未命名批次'))
            if intent.action == 'retry':
                if intent.batch_id in self._ops:
                    self._control_observe(replace(old, outcome='skipped', phase='completed', reason='这批已有后台操作'))
                    return
                prepared = self.store.begin_control_retry(intent.batch_id, intent.platform, intent.store_generation,
                                                          intent.media_selection)
                if prepared is None:
                    self._control_observe(replace(old, outcome='skipped', phase='completed', reason='批次现在不能重试'))
                    return
                state, identity = prepared
                self._controlled_ops[intent.batch_id] = intent, state, identity
                self._ops[intent.batch_id] = state
                self._control_observe(replace(old, outcome='applied', phase='running', total=state['total'],
                                              reason='正在重排符合范围的失败项，不代表已经下载'))
                self._run_ops(first=intent.batch_id)
            else:
                n = self.store.control_user_hold(intent.batch_id, intent.platform, intent.action == 'hold_user',
                                                 intent.store_generation)
                if n is None:
                    result = replace(old, outcome='stale', phase='completed', reason='批次已变化，未执行')
                else:
                    pair = (intent.batch_id, intent.platform)
                    # The write has committed. A readback failure must preserve that fact and fail closed
                    # for already resident rows until a later dispatcher pass can read the remaining holds.
                    self._held_pairs.add(pair)
                    self._control_hold_refresh.add(pair)
                    result = replace(old, outcome='applied' if n else 'skipped', phase='completed', done=n, total=n,
                                     reason=('已暂停本批该平台的后续派发，正在运行的继续' if intent.action == 'hold_user'
                                             else '已解除本批该平台的用户暂停；其他保护和等待保留') if n else '用户暂停状态无需改变')
                    try:
                        self._refresh_control_holds()
                    except Exception:
                        _log.exception('平台暂停规则已保存，派发状态稍后重读')
                        result = replace(result, reason=result.reason + '；派发状态待重新读取')
                self._control_observe(result)
            self._statuses.pop(intent.batch_id, None)
            self._summary_dirty = True
        except ControlStaleError as exc:
            self._finish_stale_control(old, str(exc))
        except Exception as exc:
            # A failed stop is retryable and never removes its old state/mark.
            self._control_observe(replace(old, outcome='failed', phase=old.phase if stop else 'completed',
                                          reason=f'操作未生效：{_reason(exc)}'))

    def _finish_stale_control(self, old, reason):
        batch = old.intent.batch_id
        controlled = self._controlled_ops.get(batch)
        if controlled is not None and controlled[0] == old.intent:
            if self._ops.get(batch) is controlled[1]:
                self._ops.pop(batch)
                self._op_event_at.pop(batch, None)
            self._controlled_ops.pop(batch)
        self._control_observe(replace(old, outcome='stale', phase='completed', reason=reason))

    def _refresh_control_holds(self):
        for batch, platform in tuple(self._control_hold_refresh):
            holds = self.store.platform_holds(batch).get(batch, {})
            if holds.get(platform):
                self._held_pairs.add((batch, platform))
            else:
                self._held_pairs.discard((batch, platform))
            self._control_hold_refresh.discard((batch, platform))

    def _guarded(self, fn: Callable) -> Callable:
        """``fn`` (a callback into the window) - once the window's signals were deleted with it (a window dropped
        without its exit), the dispatcher stops by itself instead of failing every pass behind a dead window."""
        def call(*args):
            try:
                return fn(*args)
            except RuntimeError as exc:
                if "deleted" not in str(exc):
                    raise
                if not self._stop.is_set():
                    _log.info("批量队列的窗口已关闭，调度停止")
                self._stop.set()
                self._wake.set()
                return None
        return call

    @property
    def task_ids(self) -> frozenset:
        with self._ids_lock:
            return self._ids

    def has_key(self, key: str) -> bool:
        """Whether a resident row has this link key (``task_state._url_key``); memory only."""
        with self._ids_lock:
            return key in self._keys

    def task_ids_for_batches(self, batch_ids: Iterable[str]) -> frozenset:
        """Resident ids for a receipt scope; immutable memory snapshot, never queries the queue."""
        with self._ids_lock:
            return frozenset(task_id for batch_id in batch_ids
                             for task_id in self._batch_ids.get(str(batch_id), ()))

    def _publish_ids(self) -> None:
        with self._ids_lock:
            self._ids = frozenset(self.resident)
            self._keys = frozenset(item.key for item in self.resident.values())
            batches = {}
            for task_id, item in self.resident.items():
                batches.setdefault(item.batch_id, set()).add(task_id)
            self._batch_ids = {batch_id: frozenset(ids) for batch_id, ids in batches.items()}

    def regular_snapshot(self) -> list[dict]:
        """One ownership boundary for tasks.json, even during concurrent eviction."""
        with self._ids_lock:
            return [d for d in self.scheduler.snapshot() if d.get("spec", {}).get("id") not in self._ids]

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="bulk-queue")
        self._thread.start()

    def wake(self) -> None:
        self._idle = False
        self._claim_at = 0.0
        self._wake.set()

    def action(self, batch_id: str, action: str, *, media_selection: tuple | None = None,
               platform: str | None = None) -> None:
        """A batch action of the bulk manager.  'resume' also lifts the batch's holds (its held platforms and the rows
        the user took out of the main list); 'release' lifts the holds only ('继续这些'); 'hold' (the user's) and
        'retry' / 'release' with ``platform`` act on that platform of the batch only."""
        if action not in ("pause", "resume", "cancel", "retry", "delete", "release", "hold"):
            raise ValueError("未知批量操作")
        if action == "hold" and not platform:
            raise ValueError("未知批量操作")
        self._actions.put((batch_id, action, media_selection, platform))
        self.wake()

    def release_rows(self, task_ids) -> int:
        """C10 ``_bulk_release``: rows leave the main list.  Finished ones settle with their real outcome; the others
        go back to pending, held ('user_removed') until their batch or platform goes on.  Returns how many are ours."""
        ids = [t for t in task_ids if t in self.task_ids]
        if ids:
            self._actions.put(("", "_release", None, ids))
            self.wake()
        return len(ids)

    def resume_held(self) -> None:
        """「继续队列」/「继续批量下载」: the batches held at this start go on."""
        self._actions.put(("", "_resume_held", None, None))
        self.wake()

    def login_saved(self, platform: str) -> None:
        """A login of ``platform`` was saved: the breaker's holds of it end in every batch."""
        self._actions.put(("", "_login_saved", None, str(platform or "")))
        self.wake()

    def stop(self, timeout: float = 5.0) -> bool:
        self._stop.set()
        self.wake()
        if self._thread is not None:
            self._thread.join(timeout)
            return not self._thread.is_alive()
        return True

    def unload_for_exit(self) -> int:
        """The exit, after ``stop``: the rows that wait in the queue and never started go back to pending as they are
        (clean), so the next start neither marks them interrupted nor scans their whole listing.  Returns how many."""
        if self._thread is not None and self._thread.is_alive():
            return 0
        pairs = self.scheduler.unload_queued(list(self.resident))
        if pairs:
            self.store.release_many([(self.resident[tid].id, snap) for tid, snap in pairs])
            for tid, _snap in pairs:
                self._drop(tid)
            self._publish_ids()
        return len(pairs)

    def checkpoint(self) -> None:
        """Called after scheduler.shutdown, when its final requeue state is stable (one transaction)."""
        rows = []
        blocks = None
        for task_id, item in list(self.resident.items()):
            status, snapshot, _pausing = self.scheduler.task_snapshot(task_id)
            if snapshot is not None:
                if status == PAUSED:
                    if blocks is None:
                        blocks = self._blocks(self.clock())
                    self._note_platform_pause(task_id, item, self._last_status.get(task_id, ""), blocks)
                    snapshot["bulk_user_paused"] = self._user_paused(task_id)
                rows.append((item.id, snapshot))
        self.store.save_states(rows)

    def _run(self) -> None:
        keep = getattr(self.store, "keep_connection", None)
        if keep is not None:
            keep()                                    # v0.17: one connection for this thread's work
        try:
            while not self._stop.is_set() and not getattr(self.scheduler, "stopped", False):
                if self._idle and not self.resident and self._actions.empty() and not self._ops:
                    self._wake.wait(1.0)              # no ready batch has rows: no database work until woken
                    self._wake.clear()
                    continue
                try:
                    self.tick(paced=True)
                    self._error_text = ""
                except Exception as exc:  # keep the durable rows available for a later retry
                    self._failed(exc)
                self._wake.wait(self._pause())
                self._wake.clear()
        finally:
            drop = getattr(self.store, "drop_connection", None)
            if drop is not None:
                try:
                    drop()
                except Exception:  # noqa: BLE001
                    _log.exception("关闭批量队列数据库连接出错")

    def _pause(self) -> float:
        """How long the loop waits for the next pass: briefly while an admitted row is about to start (its pacing gap
        begins at its start) or a pacing gap is about to end, else a quarter second."""
        now = time.monotonic()
        if self._ops:
            return 0.01                               # (a chunked operation goes on)
        if any(now - t < QUICK_SECONDS for t in self._admitted.values()):
            return 0.05
        if self._pace_due is not None:
            return max(0.02, min(0.25, self._pace_due))
        return 0.25

    def _failed(self, exc: Exception) -> None:
        """A pass failed: logged in full the first time, then one line a minute while it keeps failing the same way."""
        recovery = getattr(self.store, "recovery", None)
        if recovery and recovery.get("path") != self._recovery_seen:
            self._recovery_seen = recovery["path"]
            # The old database no longer owns these live rows. Keep them in the scheduler as ordinary tasks;
            # tasks.json can now preserve them, and re-import still checks its active URL index.
            self.resident.clear()
            for book in (self._finishing, self._saved_status, self._saved, self._last_status, self._waiting,
                         self._admitted, self._statuses, self._ops):
                book.clear()
            self._publish_ids()
            self._prepared = False
            self._queued_retries.clear()
            self._control_hold_refresh.clear()
            self._idle = False
            self.on_update({"recovery": dict(recovery)})
        text = str(exc) or type(exc).__name__
        now = time.monotonic()
        if text == self._error_text and now - self._error_at < ERROR_LOG_SECONDS:
            return
        if text != self._error_text:
            _log.exception("批量队列调度失败：%s", _reason(exc))
        else:
            _log.warning("批量队列调度仍然失败：%s", _reason(exc))
        self._error_text, self._error_at = text, now
        self.on_update({"error": f"批量队列暂缓：{_reason(exc)}"})

    def _prepare(self) -> None:
        """Once, on the thread that runs the dispatcher: v0.16's schema (its index takes seconds on a million rows),
        the start-up holds marked, the held platforms read."""
        self._prepared = False
        check = getattr(self.store, "check_integrity", None)
        if check is not None:
            check()
        try:
            made = self.store.ensure_v016_schema()
            if made:
                _log.info("批量队列数据库已升级：%s", "、".join(made))
            if self._startup_held:
                self.store.mark_startup_hold(self._startup_held)
            self._held_pairs = {(b, p) for b, plats in self.store.platform_holds().items() for p in plats}
        except Exception as exc:  # noqa: BLE001 - retry preparation before admitting tasks without persisted holds
            _log.warning("批量队列数据库升级失败：%s", _reason(exc))
            raise
        self._prepare_v017()
        held_now = getattr(self.store, "startup_held", lambda: ())()
        if self._startup_held or held_now:
            self.on_update({"startup_held": dict(held_now)})
        ensure = getattr(self.store, "ensure_import_metadata", None) or getattr(self.store, "ensure_v018_schema", None)
        if ensure is not None:
            ensure()
        if getattr(self.store, "recovery", None):
            self._recovery_seen = self.store.recovery["path"]
            self.on_update({"recovery": dict(self.store.recovery)})
        self._prepared = True

    def _prepare_v017(self) -> None:
        """v0.17: the tables of what the dispatcher remembers, read back; unfinished chunked operations go on."""
        ensure = getattr(self.store, "ensure_v017_schema", None)
        if ensure is None:
            return
        try:
            made = ensure()
            if made:
                _log.info("批量队列数据库已升级：%s", "、".join(made))
            state = self.store.bulk_state()
            now = self.clock()
            for p, (last, gap) in state["runtime"].items():
                if p not in self._last_start:
                    self._last_start[p] = min(float(last), now)       # (a clock set back never blocks a platform)
                    self._gap[p] = max(0.0, float(gap))
            for key, run in state["streak"].items():
                self._streak.setdefault(key, run)
            self._told_done |= set(state["told"])
            for op in self.store.unfinished_ops():
                if op["batch_id"] not in self._ops:
                    self._ops[op["batch_id"]] = op
                    _log.info("批量批次 %s 上次没做完的%s接着做", op["batch_id"], OP_WORDS.get(op["op"], op["op"]))
        except Exception as exc:  # noqa: BLE001 - retry rather than forget persisted pacing and operations
            _log.warning("批量队列的 v0.17 数据读取失败：%s", _reason(exc))
            raise

    def _pacing(self, platform: str) -> tuple[float, float, int]:
        try:
            return _pace(self.pacing("sites" if platform.startswith(sites.RATE_KEY_PREFIX) else platform))
        except Exception:  # noqa: BLE001 - a broken settings hook means no pacing, never a stopped queue
            return 0.0, 0.0, 0

    def _user_paused(self, task_id: str) -> bool:
        """Whether a paused row was paused by the user (it stays paused when it comes back), not by its batch's pause
        or by 暂停本平台 (it goes on with them)."""
        return task_id not in self._paused_by_batch and task_id not in self._paused_by_platform

    def _note_platform_pause(self, task_id: str, item, prev: str, blocks: dict) -> None:
        """A paused row that was queued or running at the last pass while its platform is paused now: 暂停本平台 paused
        it, so it waits in the bulk queue and goes on with the platform (``prev``: its status at the last pass)."""
        if (prev in (QUEUED, RUNNING) and blocks.get(item.platform) == "paused"
                and task_id not in self._paused_by_batch and task_id not in self._paused_by_platform):
            self._paused_by_platform[task_id] = prev == QUEUED

    def _drop(self, task_id: str) -> None:
        self.resident.pop(task_id, None)
        for book in (self._finishing, self._saved_status, self._saved, self._last_status, self._waiting,
                     self._admitted, self._paused_by_platform):
            book.pop(task_id, None)
        for book in (self._paused_by_batch, self._cancel_requested, self._releasing):
            book.discard(task_id)
        self._retry_after_settle.pop(task_id, None)

    def _apply_actions(self) -> None:
        while True:
            try:
                batch_id, action, media_selection, arg = self._actions.get_nowait()
            except queue.Empty:
                return
            self._summary_dirty = True
            self._statuses.clear()
            if action in ('_control', '_stop_control'):
                self._apply_control(arg, stop=action == '_stop_control')
                continue
            if action == "_release":
                self._releasing.update(t for t in arg if t in self.resident)
                continue
            if action == "_resume_held":
                rows = self.store.resume_held(self._startup_held)
                self._startup_held.clear()
                self.on_update({"action": "resume_held", "rows": rows})
                continue
            if action == "_login_saved":
                for bid in self.store.release_platform_everywhere(arg):
                    self._held_pairs.discard((bid, arg))
                self._streak = {k: v for k, v in self._streak.items() if k[1] != arg}
                self._clear_streak(None, arg)
                self.on_update({"action": "login_saved", "platform": arg})
                continue
            if action in ("resume", "retry") and media_selection is not None:
                self.store.repair_media_selection(batch_id, *media_selection)
            if action == "pause":
                self.store.pause_batch(batch_id)
            elif action == "resume":
                self.store.resume_batch(batch_id)
                self._lift(batch_id, None)
            elif action == "release":
                self._lift(batch_id, arg)
            elif action == "hold":
                self.store.hold_platform(batch_id, arg, "user")
                self._held_pairs.add((batch_id, arg))
            elif action in ("cancel", "retry", "delete"):
                self._begin_op(batch_id, action, arg if action == "retry" else None)
            for task_id, item in list(self.resident.items()):
                if item.batch_id != batch_id:
                    continue
                if action == "pause":
                    # (queued rows go back to pending in the pass: clean, no full scan when the batch goes on)
                    status, _snap, pausing = self.scheduler.task_snapshot(task_id)
                    if status == RUNNING and not pausing and task_id not in self._paused_by_batch:
                        self._paused_by_batch.add(task_id)
                        self.scheduler.pause(task_id)
                elif action == "retry" and (arg is None or item.platform == arg or lane_key(item) == arg):
                    if self.scheduler.task_snapshot(task_id)[0] in (FAILED, NEED_LOGIN, NEED_VERIFY):
                        self._retry_after_settle[task_id] = arg
                elif action == "cancel":
                    self._cancel_requested.add(task_id)
                    self.scheduler.cancel(task_id)
            self.on_update({"batch_id": batch_id, "action": action, "platform": arg or ""})

    def _begin_op(self, batch_id: str, op: str, platform: str | None) -> None:
        """v0.17: start a chunked cancel / delete / retry (its chunks run in the passes, ``_run_ops``); a store
        without them does it at once (v0.16)."""
        begin = getattr(self.store, "begin_op", None)
        if begin is None:
            {"cancel": lambda: self.store.cancel_batch(batch_id),
             "retry": lambda: self.store.retry_failed(batch_id, platform=platform),
             "delete": lambda: self.store.delete_batch(batch_id)}[op]()
            return
        running = self._ops.get(batch_id)
        if op == "retry" and running is not None:
            if running["op"] != "retry":
                return
            current = running.get("platform")
            if current is None or current == platform:
                return                         # the running retry already covers this request
            if platform is not None:
                waiting = self._queued_retries.setdefault(batch_id, [])
                if platform not in waiting:
                    self._supersede_control(batch_id)
                    waiting.append(platform)
                return
        if op != "retry" or platform is None:
            self._queued_retries.pop(batch_id, None)
        state = begin(batch_id, op, platform)
        if state is None:
            return
        self._supersede_control(batch_id)
        if op == "retry" and platform is None:
            self._told_done.discard(batch_id)          # (its end may be told again)
        self._ops[batch_id] = state
        self._op_event_at.pop(batch_id, None)
        self._run_ops(first=batch_id)

    def _supersede_control(self, batch_id):
        controlled = self._controlled_ops.pop(batch_id, None)
        if controlled is not None:
            with self._control_lock:
                old = self._control_history[controlled[0].operation_id]
            self._control_observe(replace(old, phase='completed', reason='另一批次操作已接管，旧停止入口不再适用'))

    def _run_ops(self, first: str | None = None) -> None:
        """Chunks of the running operations for ``OP_SLICE_SECONDS`` at most (``first``: that one's first chunk at
        once), with their progress events."""
        if not self._ops:
            return
        start = time.monotonic()
        order = sorted(self._ops, key=lambda b: b != first)
        for batch_id in order:
            state = self._ops.get(batch_id)
            if state is None:
                continue
            done = False
            blocked = False
            while True:
                controlled = self._controlled_ops.get(batch_id)
                if controlled is not None and controlled[1] is state:
                    try:
                        done = self.store.step_control_retry(state, controlled[0].store_generation, controlled[2])
                    except ControlStaleError as exc:
                        with self._control_lock:
                            old = self._control_history[controlled[0].operation_id]
                        self._finish_stale_control(old, str(exc))
                        blocked = True
                        break
                    except Exception as exc:
                        with self._control_lock:
                            old = self._control_history[controlled[0].operation_id]
                        self._control_observe(replace(old, outcome='failed', reason=f'重排尚未提交：{_reason(exc)}'))
                        blocked = True
                        break
                else:
                    done = self.store.step_op(state)
                if done or time.monotonic() - start >= OP_SLICE_SECONDS or (first is not None and batch_id == first):
                    break
            if blocked:
                continue
            self._summary_dirty = True
            self._statuses.pop(batch_id, None)
            self._op_progress(state, done)
            if done:
                self._ops.pop(batch_id, None)
                self._op_event_at.pop(batch_id, None)
                if state["op"] == "retry" and state["done"]:
                    self.wake()
                if state["op"] == "retry" and self._queued_retries.get(batch_id):
                    next_platform = self._queued_retries[batch_id].pop(0)
                    if not self._queued_retries[batch_id]:
                        self._queued_retries.pop(batch_id, None)
                    next_state = self.store.begin_op(batch_id, "retry", next_platform)
                    if next_state is not None:
                        self._ops[batch_id] = next_state
                if state["op"] == "retry" and state.get("remaining_only"):
                    self.on_update({"startup_held": dict(self.store.startup_held())})
            if time.monotonic() - start >= OP_SLICE_SECONDS:
                break

    def _op_progress(self, state: dict, finished: bool) -> None:
        """A progress event of a chunked operation: at most every ``OP_EVENT_SECONDS``, and when it is finished."""
        mono = time.monotonic()
        last = self._op_event_at.get(state["batch_id"])
        if not finished and last is not None and mono - last < OP_EVENT_SECONDS:
            return
        self._op_event_at[state["batch_id"]] = mono
        info = {"batch_id": state["batch_id"], "op": state["op"], "done": int(state["done"]),
                "total": max(int(state["total"]), int(state["done"])), "finished": bool(finished)}
        if state.get("remaining_only"):
            info["remaining_only"] = True
        controlled = self._controlled_ops.get(state['batch_id'])
        if controlled is not None and controlled[1] is state:
            try:
                self.on_update({"op": info})
            except Exception:
                _log.exception('批量重排分段已提交，旧进度通知失败')
        else:
            self.on_update({"op": info})
        if controlled is not None and controlled[1] is state:
            intent = controlled[0]
            with self._control_lock:
                old = self._control_history[intent.operation_id]
            empty = finished and int(state['done']) == 0
            self._control_observe(replace(old, outcome='skipped' if empty else 'applied',
                                          phase='completed' if finished else 'running',
                                          done=int(state['done']), total=int(state['total']),
                                          reason=('没有实际重排项；已在其他队列的链接仍保留失败' if empty else
                                                  '重排完成；未重排的仍保留失败，实际下载服从现有保护')
                                          if finished else '正在重排失败项'))
            if finished:
                self._controlled_ops.pop(state['batch_id'], None)

    def _lift(self, batch_id: str, platform: str | None) -> None:
        """The holds of a batch end (all, or ``platform``'s): its held platforms and the rows taken out of the list."""
        holds = self.store.platform_holds(batch_id).get(batch_id, {})
        def matches(key):
            return platform is None or key == platform or (
                platform == "sites" and key.startswith(sites.RATE_KEY_PREFIX))
        for p in holds:
            if matches(p):
                self.store.release_platform(batch_id, p)
                self._clear_streak(batch_id, p)
        self.store.release_item_holds(batch_id, platform)
        self._held_pairs = {k for k in self._held_pairs if not (k[0] == batch_id and matches(k[1]))}
        self._streak = {k: v for k, v in self._streak.items()
                        if not (k[0] == batch_id and matches(k[1]))}
        self._clear_streak(batch_id, platform)

    def _clear_streak(self, batch_id: str | None, platform: str | None) -> None:
        clear = getattr(self.store, "clear_streak", None)
        if clear is not None:
            clear(batch_id, platform)

    def tick(self, *, paced: bool = False) -> None:
        """One bounded pass; exposed for deterministic lifecycle/capacity tests.  ``paced`` (the dispatcher's own
        loop): after a claim found nothing, the next one waits RETRY_CLAIM_SECONDS unless something woke the queue."""
        if not self._prepared:
            self._prepare()
        self._apply_actions()
        self._refresh_control_holds()
        self._run_ops()
        now = self.clock()
        statuses: dict[str, str] = {}
        unloaded: set = set()
        retry: set = set()
        unload: dict[str, str] = {}                   # queued task id -> its hold when it goes back to pending
        saves: list = []
        checkpoint = time.monotonic() - self._checkpoint_at >= CHECKPOINT_SECONDS
        blocks: dict | None = None
        for task_id, item in list(self.resident.items()):
            batch_status = statuses.get(item.batch_id)
            if batch_status is None:
                batch_status = statuses[item.batch_id] = self._batch_status(item.batch_id)
            status, snapshot, pausing = self.scheduler.task_snapshot(task_id)
            if not status:
                self._lost(task_id, item, retry)
                unloaded.add(task_id)
                continue
            # (its status at the last pass; a row admitted since then waits to start: 'queued')
            prev = self._last_status.get(task_id) or (QUEUED if task_id in self._waiting else "")
            if status == QUEUED and prev == PAUSED:
                self._waiting.setdefault(task_id, lane_key(item))
            if status != PAUSED:
                self._paused_by_platform.pop(task_id, None)
            self._note_start(task_id, item, status, now)
            self._last_status[task_id] = status
            if status == PAUSED:
                if prev in (QUEUED, RUNNING) and task_id not in self._paused_by_platform:
                    if blocks is None:
                        blocks = self._blocks(now)
                    self._note_platform_pause(task_id, item, prev, blocks)
                snapshot["bulk_user_paused"] = self._user_paused(task_id)
                if self._paused_by_platform.get(task_id):          # (it never started: queued again as it was)
                    snapshot.update(status=QUEUED, message="", ended=0.0, clean=True)
            if batch_status == "canceled" and status not in TERMINAL:
                if task_id not in self._cancel_requested:
                    self._cancel_requested.add(task_id)
                    self.scheduler.cancel(task_id)
                continue
            if status in TERMINAL:
                if self._settle(task_id, item, status, snapshot, batch_status, retry):
                    unloaded.add(task_id)
                continue
            releasing = task_id in self._releasing
            if releasing or batch_status == "paused":
                if status == QUEUED:
                    unload[task_id] = "user_removed" if releasing else ""
                elif status == RUNNING:
                    if releasing and not pausing:
                        self.scheduler.pause(task_id)
                    elif not releasing and task_id not in self._paused_by_batch and not pausing:
                        self._paused_by_batch.add(task_id)
                        self.scheduler.pause(task_id)
                elif status == PAUSED:
                    if releasing:
                        snapshot["bulk_user_paused"] = False
                    if self._park(task_id, item, snapshot, "user_removed" if releasing else ""):
                        unloaded.add(task_id)
                continue
            if status == QUEUED:
                if blocks is None:
                    blocks = self._blocks(now)
                if (item.platform in blocks or lane_key(item) in blocks
                        or (item.batch_id, lane_key(item)) in self._held_pairs
                        or (item.batch_id, item.platform) in self._held_pairs):
                    unload[task_id] = ""
                    continue
            if status == PAUSED and task_id in self._paused_by_batch:
                if self._park(task_id, item, snapshot, ""):
                    unloaded.add(task_id)
                continue
            if status == PAUSED and task_id in self._paused_by_platform:
                if self._park(task_id, item, snapshot, ""):
                    unloaded.add(task_id)
                continue
            if self._saved_status.get(task_id) != status or (checkpoint and self._changed(task_id, snapshot)):
                saves.append((item.id, snapshot))
                self._saved_status[task_id] = status
                self._saved[task_id] = snapshot
        if unload:
            unloaded |= self._unload(unload)
        if saves:
            self.store.save_states(saves)
        if checkpoint:
            self._checkpoint_at = time.monotonic()
        if unloaded:
            for task_id in unloaded:
                self._drop(task_id)
            self._publish_ids()
            self._summary_dirty = True
            self.on_unloaded(unloaded)
            self.on_update({"settled": len(unloaded)})
        for batch_id, platform in retry:
            self.store.retry_failed(batch_id, platform=platform)
        if unloaded:
            self._finished({self._settled.pop(t) for t in list(self._settled)} - {b for b, _p in retry})
        if not (self._stop.is_set() or getattr(self.scheduler, "stopped", False)):
            self._claim(now, blocks, paced)
        self._report()

    def _settle(self, task_id: str, item, status: str, snapshot: dict, batch_status: str, retry: set) -> bool:
        """A row ended: its real outcome goes to the queue once its worker has left (True: it was unloaded)."""
        outcome = FAILED if status in (NEED_LOGIN, NEED_VERIFY) else status
        message = str(snapshot.get("message") or "")
        if batch_status == "canceled" and status in (NEED_LOGIN, NEED_VERIFY):
            outcome, message = CANCELED, "批次已取消"
            snapshot["status"] = CANCELED
        # Retain the active key until every worker/helper has left. A terminal
        # checkpoint also recovers a crash between unload and settlement.
        self.store.save_state(item.id, snapshot)
        if self.scheduler.forget(task_id, dormant=True) is None:
            return False
        self._finishing[task_id] = (outcome, message, snapshot, "")
        run = self._run_after(item, status, snapshot) if batch_status != "canceled" else None
        if run is not None and self._streak_kw:
            # v0.17: the breaker's run is written in the transaction that settles the row
            self.store.settle(item.id, outcome, message, snapshot=snapshot,
                              streak=(item.batch_id, lane_key(item), run[0], run[1]))
        else:
            self.store.settle(item.id, outcome, message, snapshot=snapshot)
        self._settled[task_id] = item.batch_id
        if batch_status != "canceled":
            self._count_outcome(item, status, snapshot, run)
        if task_id in self._retry_after_settle:
            retry.add((item.batch_id, self._retry_after_settle[task_id]))
        return True

    def _park(self, task_id: str, item, snapshot: dict, hold: str) -> bool:
        """A paused row leaves the main list and waits as pending (``hold`` it when the user took it out)."""
        self.store.save_state(item.id, snapshot)
        if self.scheduler.forget(task_id, dormant=True) is None:
            return False
        self._finishing[task_id] = ("pending", "", snapshot, hold)
        self.store.release_many([(item.id, snapshot)], hold=hold)
        return True

    def _unload(self, unload: dict) -> set:
        """Rows waiting in the queue go back to pending in one transaction (clean: queued again as they are)."""
        pairs = self.scheduler.unload_queued(list(unload))
        groups: dict[str, list] = {}
        for task_id, snap in pairs:
            item = self.resident[task_id]
            self._finishing[task_id] = ("pending", "", snap, unload[task_id])
            groups.setdefault(unload[task_id], []).append((item.id, snap))
        for hold, rows in groups.items():
            self.store.release_many(rows, hold=hold)
        return {task_id for task_id, _snap in pairs}

    def _finished(self, batch_ids: set) -> None:
        """Tell the window once when a batch it was downloading has ended (「批量下载完成」)."""
        for batch_id in batch_ids:
            if batch_id in self._told_done:
                continue
            batch = self.store.get_batch(batch_id) or {}
            if batch.get("status") == "complete":
                self._told_done.add(batch_id)
                mark = getattr(self.store, "mark_told", None)
                if mark is not None:
                    mark(batch_id, self.clock())
                counts = batch.get("counts") or {}
                self.on_update({"finished": {"batch_id": batch_id, "name": batch.get("name") or "",
                                             "done": int(counts.get("done") or 0),
                                             "failed": int(counts.get("failed") or 0)}})

    def _lost(self, task_id: str, item, retry: set) -> None:
        """A row is not in the main list any more."""
        final = self._finishing.get(task_id)
        if final is not None:                   # (unloaded, but its queue update failed last time)
            outcome, message, saved, hold = final
            if outcome == "pending":
                self.store.release_many([(item.id, saved)], hold=hold)
            else:
                self.store.settle(item.id, outcome, message, snapshot=saved)
                if task_id in self._retry_after_settle:
                    retry.add((item.batch_id, self._retry_after_settle[task_id]))
            return
        # Removed without _bulk_release: as C10 says for a removal - a finished row keeps its outcome, an unfinished
        # one waits as pending, held, and never reappears on its own.
        last = self._last_status.get(task_id, "")
        if last in TERMINAL:
            self.store.settle(item.id, FAILED if last in (NEED_LOGIN, NEED_VERIFY) else last, "")
        else:
            self.store.release_many([(item.id, None)], hold="user_removed")

    def _batch_status(self, batch_id: str) -> str:
        """A batch's status, read again every STATUS_SECONDS (this thread's own actions drop the cache)."""
        mono = time.monotonic()
        hit = self._statuses.get(batch_id)
        if hit is None or mono - hit[1] >= STATUS_SECONDS:
            hit = self._statuses[batch_id] = (self.store.batch_status(batch_id), mono)
        return hit[0]

    def _note_start(self, task_id: str, item, status: str, now: float) -> None:
        if task_id not in self._waiting or status == QUEUED:
            return
        del self._waiting[task_id]
        self._admitted.pop(task_id, None)
        if status in (RUNNING, DONE, FAILED, NEED_LOGIN, NEED_VERIFY):
            key = lane_key(item)
            lo, hi, cap = self._pacing(key)
            self._last_start[key] = now
            gap = self._gap[key] = self._rng.uniform(lo, hi) if hi > 0 else 0.0
            note = getattr(self.store, "note_start", None)
            if note is not None and (hi > 0 or cap):
                # v0.17: the start and its gap (bulk_runtime) with the day's count, one transaction
                day = _day(now) if cap else None
                total = note(key, now, gap, day)
                if day:
                    self._daily[(key, day)] = total
            elif cap:
                day = _day(now)
                self._daily[(key, day)] = self.store.add_daily(key, day)

    def _changed(self, task_id: str, snapshot: dict) -> bool:
        """Whether a checkpoint has something new to write (a queued row's wait text alone is nothing new)."""
        old = self._saved.get(task_id)
        if old is None:
            return True
        if snapshot.get("status") == QUEUED:
            return {k: v for k, v in snapshot.items() if k != "message"} != \
                {k: v for k, v in old.items() if k != "message"}
        return snapshot != old

    @property
    def _streak_kw(self) -> bool:
        """The store's settle takes the breaker's run (v0.17)."""
        return hasattr(self.store, "bulk_state")

    def _run_after(self, item, status: str, snapshot: dict) -> tuple | None:
        """The breaker's run of the row's batch and platform after this outcome: (refusal, n) - ('', 0) when a
        success ends it - or None when the outcome changes nothing."""
        refusal = refusal_of(status, snapshot)
        if refusal == "ok":
            return ("", 0) if (item.batch_id, lane_key(item)) in self._streak else None
        if not refusal:
            return None
        old = self._streak.get((item.batch_id, lane_key(item)))
        return refusal, (old[1] + 1 if old and old[0] == refusal else 1)

    def _count_outcome(self, item, status: str, snapshot: dict, run: tuple | None = None) -> None:
        """The breaker: ``breaker()`` equal final refusals in a row of one platform in one batch, with no success
        between, hold that platform of that batch (its rows stay pending) and tell the window once.  ``run``: what
        ``_run_after`` said (computed here when not given)."""
        refusal = refusal_of(status, snapshot)
        platform = lane_key(item)
        key = (item.batch_id, platform)
        if refusal == "ok":
            self._streak.pop(key, None)
            return
        if not refusal:
            return
        if run is None:
            run = self._run_after(item, status, snapshot)
        n = run[1]
        self._streak[key] = (refusal, n)
        try:
            limit = int(self.breaker() or 0)
        except (TypeError, ValueError):
            limit = DEFAULT_BREAKER
        if limit <= 0 or n < limit or key in self._held_pairs:
            return
        pending = self.store.hold_platform(item.batch_id, platform, refusal)
        self._held_pairs.add(key)
        self._streak.pop(key, None)
        self._clear_streak(item.batch_id, platform)
        name = (self.store.get_batch(item.batch_id) or {}).get("name") or ""
        _log.warning("批量批次「%s」的 %s 连续 %d 条%s，已暂停这批的该平台（还有 %d 条）",
                     name, lane_label(platform), n, REFUSAL_WORDS.get(refusal, refusal), pending)
        self.on_update({"breaker": {"batch_id": item.batch_id, "name": name, "platform": platform,
                                    "reason": refusal, "pending": pending, "refusals": n}})

    def _blocks(self, now: float) -> dict:
        """{platform: block} of the platforms whose bulk rows wait now (Scheduler.platform_states, once a pass)."""
        try:
            states = self.scheduler.platform_states(now)
        except Exception:  # noqa: BLE001 - a broken state read never stops the queue; nothing counts as blocked
            return {}
        out = {p: b for p, (b, _until) in states.items() if b in BLOCKING}
        site_states = getattr(self.scheduler, "site_states", None)
        if site_states is not None:
            for site, row in site_states(now).items():
                if row.get("state") == "cooldown":
                    out[sites.RATE_KEY_PREFIX + site] = "cooldown"
        return out

    def _today(self, platform: str, day: str) -> int:
        key = (platform, day)
        if key not in self._daily:
            self._daily = {k: v for k, v in self._daily.items() if k[1] == day}
            self._daily[key] = self.store.daily_count(platform, day)
        return self._daily[key]

    def _quotas(self, now: float, resident: dict) -> dict:
        """{platform: rows it may take now}: up to ``resident_cap``; a paced platform one row once its gap since the
        last bulk start passed and none of its rows waits to start, and none past its daily cap."""
        try:
            _max, limits = self.scheduler.get_limits()
        except Exception:  # noqa: BLE001 - a settings callback: as without limits
            limits = {}
        limits = limits if isinstance(limits, dict) else {}
        waiting: dict[str, int] = {}
        for p in self._waiting.values():
            waiting[p] = waiting.get(p, 0) + 1
        day = _day(now)
        quotas = {}
        due = None
        pending_sites = getattr(self.store, "pending_sites", lambda: ())()
        keys = set(_registry_keys()) | set(resident) | {sites.RATE_KEY_PREFIX + s for s in pending_sites}
        for p in keys:
            is_site = p.startswith(sites.RATE_KEY_PREFIX)
            q = (1 if is_site else resident_cap(limits.get(p, 2))) - resident.get(p, 0)
            lo, hi, cap = self._pacing(p)
            if hi > 0:
                gap_end = self._last_start.get(p, float("-inf")) + self._gap.get(p, 0.0)
                q = min(q, 1) if now >= gap_end and not waiting.get(p) else 0
                if now < gap_end and not waiting.get(p):
                    due = gap_end - now if due is None else min(due, gap_end - now)
            if cap:
                q = min(q, cap - self._today(p, day) - waiting.get(p, 0))
            quotas[p] = max(0, q)
        self._pace_due = due
        return quotas

    def _claim(self, now: float, blocks: dict | None, paced: bool) -> None:
        room = min(self.chunk, self.window - len(self.resident))
        mono = time.monotonic()
        if room <= 0 or (paced and mono < self._claim_at):
            return
        if blocks is None:
            blocks = self._blocks(now)
        resident: dict[str, int] = {}
        for item in self.resident.values():
            resident[item.platform] = resident.get(item.platform, 0) + 1
            if item.platform == "sites":
                key = lane_key(item)
                resident[key] = resident.get(key, 0) + 1
        quotas = self._quotas(now, resident)
        if not any(q > 0 for p, q in quotas.items() if p not in blocks):
            return                                    # (every platform is full, paced or blocked: no database work)
        items = self.store.claim(room, exclude_keys=self.scheduler.unfinished_url_keys(),
                                 quotas=quotas, blocked=set(blocks), resident=resident)
        if not items:
            if not self.resident and not getattr(self.store, "last_ready", 1):
                self._idle = True                     # nothing to claim until something wakes the queue
            else:
                wait = RETRY_CLAIM_SECONDS if self._pace_due is None else min(RETRY_CLAIM_SECONDS, self._pace_due)
                self._claim_at = mono + wait
            return
        self._summary_dirty = True
        for item in items:
            self._admit(item)

    def _admit(self, item) -> None:
        try:
            if item.platform == "sites":
                route = safe_classify(item.url)
                if route.platform.value != "unknown":
                    item = self.store.judge_site(item, route)
                elif item.kind == "unknown":
                    match = sites.match(item.url)     # offline, once, on the bulk thread; never during import
                    reason = match.reason if match.verdict not in ("ok", "undecided") else ""
                    kind = match.kind if match.kind in ("profile", "collection") else "single"
                    item = self.store.judge_site(item, kind=kind, reason=reason)
                    if reason:
                        self.store.settle(item.id, FAILED, reason)
                        self.on_update({"batch_id": item.batch_id, "error": reason})
                        return
            if self.scheduler.find_active(item.url) is not None:
                # A normal/subscription task owns this URL. Keep the bulk row durable.
                self.store.release(item.id)
                return
            spec = item_spec(item)
            snapshot = dict(item.snapshot or {})
            snapshot.pop("clean", None)       # (a clean snapshot is queued again exactly as it was)
            snapshot["spec"] = spec.to_dict()
            st = TaskState.from_dict(snapshot)
            if st.status != QUEUED and not snapshot.get("bulk_user_paused", st.status == PAUSED):
                # A batch resumed / failed row retried: retain interruption protection.
                st.status = QUEUED
                st.mark_interrupted()
                st.message = "批量任务已重新排队"
                st.retries = 0
                st.not_before = 0.0
            st.priority = PRIORITY_BULK       # after manual tasks and automatic subscription updates (C8)
            self.resident[st.id] = item
            self._publish_ids()  # before callback: tasks.json must never own this row
            if self.scheduler.try_restore(st) is None:
                self.resident.pop(st.id, None)
                self._publish_ids()
                self.store.release(item.id)
            elif st.status == QUEUED:
                self._waiting[st.id] = lane_key(item)
                self._admitted[st.id] = time.monotonic()
        except Exception as exc:
            self.resident.pop(item.task_id, None)
            self._publish_ids()
            self.store.settle(item.id, FAILED, f"无法创建任务：{exc}")
            self.on_update({"batch_id": item.batch_id, "error": str(exc)})

    def _report(self) -> None:
        """The counts for BulkSummary (``on_summary``), at most once a second and only when they changed."""
        mono = time.monotonic()
        if mono - self._summary_at < SUMMARY_SECONDS:
            return
        self._summary_at = mono
        if self._summary_dirty or self._db_summary is None:
            self._db_summary = self.store.summary()
            self._summary_dirty = False
        running = sum(1 for t in self.resident if self._last_status.get(t) == RUNNING)
        counts = dict(self._db_summary, resident=len(self.resident), running=running)
        if counts != self._last_summary:
            self._last_summary = counts
            self.on_summary(dict(counts))
