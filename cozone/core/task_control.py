"""Immutable, runtime-only task control values. No Qt, settings or filesystem access."""
from dataclasses import dataclass


def task_identity(state) -> tuple[str, int]:
    """Read an assigned runtime identity; never create an identity or perform I/O."""
    owner = getattr(state, "_control_owner_token", "")
    if getattr(state, "_control_owner_identity", None) != id(state):
        owner = ""
    return owner, getattr(state, "_attempt_epoch", 0)


def task_scope_identity(state) -> tuple[str, int, int]:
    owner, epoch = task_identity(state)
    return owner, getattr(state, "_control_membership", 0), epoch


@dataclass(frozen=True)
class TaskControlRef:
    task_id: str
    owner_token: str
    membership: int
    attempt_epoch: int
    intent_id: str | None
    status: str
    url: str
    platform: str


@dataclass(frozen=True)
class ControlPlan:
    operation_id: str
    action: str
    refs: tuple[TaskControlRef, ...]
    hold: str = ""
    full_scan: bool = False
    command_kind: str = "selected"


@dataclass(frozen=True)
class ControlItem:
    ref: TaskControlRef
    outcome: str  # applied / requested / skipped / stale / failed
    reason: str = ""
    status: str = ""
    current_ref: TaskControlRef | None = None
    message: str = ""


@dataclass(frozen=True)
class ControlResult:
    operation_id: str
    action: str
    items: tuple[ControlItem, ...] = ()
    state: str = "complete"  # complete / stopped


@dataclass(frozen=True)
class StopProgress:
    ref: TaskControlRef
    run_token: str
    requested_reason: str
    ack_scope: str = "attempt"
    control_sent: bool = False
    stopped_event: bool = False
    process_exited: bool = False
    exit_code: int | None = None
    force_attempted: bool = False
    final_status: str = ""
    phase: str = "requested"  # requested / stopping / settled / superseded
    reason: str = ""


@dataclass(frozen=True)
class ControlSnapshot:
    plan: ControlPlan
    result: ControlResult | None
    progress: tuple[StopProgress, ...] = ()
    state: str = "prepared"  # prepared / applying / complete / stopped / closed
    stop_remaining: bool = False
