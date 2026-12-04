"""Pure display of backend-owned bandwidth snapshots; no scheduling or settings writes."""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class BudgetText:
    summary: str
    detail: str


def rate_text(bps: int) -> str:
    """Keep positive sub-KiB rates visible; zero is special only at budget level."""
    if type(bps) is not int or bps < 1:
        raise ValueError("positive integer bytes/second required")
    if bps < 1024:
        return f"{bps} B/s"
    if bps < 1024 * 1024:
        return f"{bps / 1024:.1f} KiB/s"
    return f"{bps / (1024 * 1024):.1f} MiB/s"


def _nonnegative(value):
    return value if type(value) is int and value >= 0 else None


def budget_text(snapshot) -> BudgetText:
    """Configuration alone never proves applied state; consume a read-only DTO."""
    unknown = BudgetText("全局媒体上限：状态待确认", "尚未收到有效的带宽状态；设置值不代表已生效。")
    if not isinstance(snapshot, Mapping):
        return unknown
    phase = snapshot.get("phase")
    values = [_nonnegative(snapshot.get(key)) for key in
              ("requested_bps", "effective_bps", "requested_slots", "slot_limit", "leased_slots", "per_slot_bps")]
    if any(value is None for value in values):
        return unknown
    requested, effective, requested_slots, slots, leased, share = values
    pending = snapshot.get("pending")
    if not isinstance(phase, str) or phase not in {"off", "applied", "pending"} or type(pending) is not bool:
        return unknown
    if pending != (phase == "pending") or effective and leased > slots:
        return unknown
    if phase == "off" and (requested or effective):
        return unknown
    if phase == "applied" and (not effective or requested != effective or share < 1 or slots < 1):
        return unknown
    if effective and (not slots or share < 1):
        return unknown
    current = rate_text(effective) if effective else "不限"
    target = rate_text(requested) if requested else "不限"
    coverage = str(snapshot.get("coverage") or "覆盖范围尚待后端确认")
    backend_reason = str(snapshot.get("reason") or "")
    if phase == "pending":
        summary = f"全局媒体上限待生效：{target}（当前{current}）"
        reason = backend_reason or "等待已有下载进程结束，新任务暂缓启动"
        detail = f"请求上限：{target}；当前上限：{current}。{reason}。不会自动中断当前下载。"
    elif phase == "applied":
        summary = f"全局媒体上限 {current}"
        detail = f"当前已生效：{current}；占用名额 {leased}/{slots}；每名额上限 {rate_text(share)}。"
        if backend_reason:
            detail += backend_reason + "。"
    else:
        summary = "全局媒体上限：不限"
        detail = "全局媒体下载上限未启用；单任务及 BT 设置仍分别适用。"
    return BudgetText(summary, detail + "\n" + coverage)


def local_wait_text(wait) -> str:
    """Only render an accepted current-attempt wait DTO; caller owns row priority."""
    if not isinstance(wait, Mapping) or wait.get("active") is not True:
        return ""
    rate = _nonnegative(wait.get("rate_bps"))
    seconds = wait.get("wait_seconds")
    if not rate or type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
        return ""
    # BT reports zero when it knows a budget wait but not its remaining time.
    if seconds == 0:
        return f"本机带宽等待（上限 {rate_text(rate)}）"
    return f"本机带宽等待（上限 {rate_text(rate)}，约 {seconds:.1f} 秒）"
