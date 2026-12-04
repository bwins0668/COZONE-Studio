"""Immutable in-memory waiting observations; projection never probes or releases gates."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class WaitTask:
    task_id: str
    platform: str
    out_dir: str
    status: str
    local_wait: str = ""
    message: str = ""
    carries_login: bool = False
    verify_wait: bool = False
    listing: bool = False
    site_key: str = ""
    not_before: float = 0.0


@dataclass(frozen=True)
class LocalWaitSnapshot:
    captured_at: float
    tasks: tuple[WaitTask, ...] = ()
    queue_paused: bool = False
    platform_pauses: tuple[str, ...] = ()
    cooldowns: tuple[tuple[str, float], ...] = ()
    site_cooldowns: tuple[tuple[str, float], ...] = ()
    rests: tuple[tuple[str, float], ...] = ()
    held_platforms: tuple[str, ...] = ()
    verification_known: bool = False
    guard_checked_at: float | None = None


@dataclass(frozen=True)
class WaitReason:
    code: str
    text: str
    scope: str
    task_ids: tuple[str, ...]
    platform: str = ""
    out_dir: str = ""
    until: float | None = None
    action: str = ""


def project(snapshot: LocalWaitSnapshot, task_ids=None) -> tuple[WaitReason, ...]:
    """All known concurrent reasons, not just the last task.message.

    Empty reasons mean no known wait in this observation, never permission to start.
    Credential guards are a last-observed memory cache with an explicit timestamp.
    """
    wanted = None if task_ids is None else frozenset(task_ids)
    cooldowns, sites, rests = dict(snapshot.cooldowns), dict(snapshot.site_cooldowns), dict(snapshot.rests)
    groups = {}

    def add(task, code, text, scope, *, until=None, action="", out_dir=""):
        platform = task.platform if scope in {"platform", "site", "task"} else ""
        key = (code, text, scope, platform, out_dir, until, action)
        groups.setdefault(key, []).append(task.task_id)

    for task in snapshot.tasks:
        if (wanted is not None and task.task_id not in wanted) or task.status not in {"queued", "paused"}:
            continue
        if task.local_wait in {"root", "disk", "net"}:
            text = {"root": "等待保存位置", "disk": "等待磁盘空间", "net": "等待网络恢复"}[task.local_wait]
            add(task, task.local_wait, text, "destination" if task.local_wait != "net" else "platform",
                action="recheck_local" if task.local_wait in {"root", "disk"} else "",
                out_dir=task.out_dir if task.local_wait != "net" else "")
        if snapshot.queue_paused:
            add(task, "queue_paused", "队列已暂停", "queue")
        if task.status == "paused":
            add(task, "task_paused", "任务已暂停", "task")
        if task.platform in snapshot.platform_pauses:
            add(task, "platform_paused", "平台已暂停", "platform")
        until = sites.get(task.site_key, 0) if task.site_key else cooldowns.get(task.platform, 0)
        if until > snapshot.captured_at:
            add(task, "cooldown", f"等待 {task.site_key} 冷却" if task.site_key else "等待平台冷却",
                "site" if task.site_key else "platform", until=until)
        if task.listing and rests.get(task.platform, 0) > snapshot.captured_at:
            add(task, "rest", "等待节奏保护", "platform", until=rests[task.platform])
        if task.carries_login and (task.verify_wait or task.platform in snapshot.held_platforms):
            add(task, "verification", "等待账号验证", "platform", action="handle_verification")
        if task.not_before > snapshot.captured_at:
            add(task, "retry", "等待重试时间", "task", until=task.not_before)
    return tuple(WaitReason(code, text, scope, tuple(ids), platform, out_dir, until, action)
                 for (code, text, scope, platform, out_dir, until, action), ids in groups.items())
