"""Independent G1 review cases, handed to G1 for implementation."""
from cozone.core import run_summary as RS, task_display as TD
from cozone.core.models import TaskSpec
from cozone.core.scheduler import FAILED, RUNNING
from cozone.core.task_state import TaskState


def test_unknown_permanent_error_is_not_reported_as_deleted():
    state = TaskState(TaskSpec(url="https://public.example/post/1", platform="sites", kind="single", out_dir="."))
    state.status = FAILED
    state.error_kind = "permanent"
    state.error_reason = ""
    assert TD.retry_skip(state, False) != "deleted"


def test_run_summary_keeps_started_task_after_it_leaves_live_table():
    state = TaskState(TaskSpec(url="https://x.com/a/status/1", platform="x", kind="single", out_dir="."))
    state.status = RUNNING
    state.started = 1
    tracker = RS.RunTracker(since=0, quiet=0)
    assert tracker.observe(1, [state]) is None
    summary = tracker.observe(2, [])
    assert summary is not None and summary.total == 1
