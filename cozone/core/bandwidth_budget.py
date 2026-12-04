"""Coordinator shares and process ownership, independent of task/options persistence."""

from __future__ import annotations

from dataclasses import dataclass
from collections import deque
import json
import os
import threading
import uuid

from .legacy_names import LEGACY_MEDIA_BUDGET_ENV as ENV_KEY
MAX_GLOBAL_KB = 2_000_000
COVERAGE = (
    "此窗口队列的媒体数据平均速率；含原生HTTP与受控SDK原生下载。"
    "不含API/协议开销、上传和系统缓冲瞬时峰值；有限预算下不支持的外部网络下载会拒绝。"
)


def integer(value, name, minimum=0, maximum=2_048_000_000):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(name)
    return value


@dataclass(frozen=True)
class BudgetConfig:
    cap_bps: int = 0
    slots: int = 6

    def __post_init__(self):
        integer(self.cap_bps, "cap_bps")
        integer(self.slots, "slots", maximum=8192)

    @property
    def width(self):
        return min(self.slots, self.cap_bps) if self.cap_bps else self.slots

    @property
    def share(self):
        return self.cap_bps // self.width if self.cap_bps and self.width else 0


@dataclass(frozen=True)
class BudgetLease:
    token: str
    epoch: int
    owner: object
    share_bps: int | None

    def worker_env(self, inherited=None):
        env = dict(os.environ if inherited is None else inherited)
        env.pop(ENV_KEY, None)
        if self.share_bps is not None:
            integer(self.share_bps, "finite_share", 1)
            env[ENV_KEY] = json.dumps(
                dict(version=1, epoch=self.epoch, token=self.token, share_bps=self.share_bps), separators=(",", ":")
            )
        return env


@dataclass(frozen=True)
class BudgetState:
    phase: str
    requested_bps: int
    effective_bps: int
    requested_slots: int
    slot_limit: int
    leased_slots: int
    per_slot_bps: int
    pending: bool
    reason: str
    coverage: str = COVERAGE
    epoch: int = 0  # owner identity only; never display implementation IDs


class BandwidthPool:
    """Reserve before Popen; retain until original process exit is observed.

    Unlimited leases are tracked too, so enabling a budget cannot falsely claim
    it has limited old unrestricted workers. No forced pause/kill/restart here.
    """

    def __init__(self, config=None):
        self._lock = threading.RLock()
        self._effective = self._requested = BudgetConfig() if config is None else config
        self._leases = {}
        self._epoch = 1

    def request(self, config):
        if not isinstance(config, BudgetConfig):
            raise ValueError("config")
        with self._lock:
            self._requested = config
            # Off->off concurrency edits preserve legacy live behavior.
            if not self._leases or not self._effective.cap_bps and not config.cap_bps:
                if config != self._effective:
                    self._epoch += 1
                    self._effective = config
            return self.state()

    def state(self):
        with self._lock:
            pending = self._requested != self._effective
            width = self._effective.width
            full = bool(self._effective.cap_bps and (not width or len(self._leases) >= width))
            reason = (
                f"等待 {len(self._leases)} 个原下载进程结束后应用；不会自动中断任务"
                if pending
                else "等待总带宽名额；已有下载结束后再开始新任务"
                if full
                else "空闲槽不借用预算；每个任务本轮预算固定"
                if self._effective.cap_bps
                else "未限制总带宽；原单任务设置仍生效"
            )
            return BudgetState(
                "pending" if pending else "applied" if self._effective.cap_bps else "off",
                self._requested.cap_bps,
                self._effective.cap_bps,
                self._requested.slots,
                width,
                len(self._leases),
                self._effective.share,
                pending,
                reason,
                epoch=self._epoch,
            )

    def reserve(self, owner):
        with self._lock:
            state = self.state()
            if (
                state.pending
                or state.effective_bps
                and (not state.slot_limit or state.leased_slots >= state.slot_limit)
            ):
                return None
            lease = BudgetLease(
                uuid.uuid4().hex, self._epoch, owner, self._effective.share if self._effective.cap_bps else None
            )
            self._leases[lease.token] = lease
            return lease

    def release(self, lease, *, reaped=False, never_spawned=False):
        with self._lock:
            if not (reaped or never_spawned) or self._leases.get(lease.token) is not lease:
                return False
            self._leases.pop(lease.token)
            if not self._leases and self._effective != self._requested:
                self._epoch += 1
                self._effective = self._requested
            return True


def read_worker_lease(env=None):
    raw = (os.environ if env is None else env).get(ENV_KEY)
    if raw is None:
        return None
    if not isinstance(raw, str) or len(raw) > 1024:
        raise ValueError("worker_budget")

    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError("duplicate_budget_field")
            result[key] = value
        return result

    value = json.loads(raw, object_pairs_hook=pairs)
    if not isinstance(value, dict) or set(value) != {"version", "epoch", "token", "share_bps"}:
        raise ValueError("worker_budget_fields")
    if type(value["version"]) is not int or value["version"] != 1:
        raise ValueError("worker_budget_version")
    integer(value["epoch"], "epoch", 1)
    integer(value["share_bps"], "share_bps", 1)
    token = value["token"]
    if not isinstance(token, str) or len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
        raise ValueError("worker_budget_token")
    return BudgetLease(token, value["epoch"], None, value["share_bps"])


class FairStarts:
    """Optional same-priority admission round-robin. Never preempts workers."""

    def __init__(self):
        self._last = {}

    def ordered(self, tasks, key):
        groups = {}
        for task in tasks:
            groups.setdefault(task.priority, {}).setdefault(key(task), deque()).append(task)
        out = []
        for priority in sorted(groups):
            queues = groups[priority]
            keys = list(queues)
            if self._last.get(priority) in keys:
                pivot = keys.index(self._last[priority]) + 1
                keys = keys[pivot:] + keys[:pivot]
            while keys:
                following = []
                for platform in keys:
                    out.append(queues[platform].popleft())
                    if queues[platform]:
                        following.append(platform)
                keys = following
        return out

    def started(self, priority, platform):
        self._last[priority] = platform  # only after identity/gates/refresh commit
