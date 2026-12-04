"""Run accounting survives removing rows, and permanent errors keep honest labels."""
from cozone.core import run_summary as R
from cozone.core import task_display as TD
from cozone.core.models import TaskSpec
from cozone.core.task_state import DONE, FAILED, RUNNING, TaskState


def _task(i):
    state = TaskState(TaskSpec(f"https://x.com/a/status/{i}", "x", "single", "."))
    state.status, state.started = RUNNING, 1.0
    return state


def test_removed_finished_rows_remain_in_run_total_and_new_file_count():
    tasks = [_task(i) for i in range(10)]
    tracker = R.RunTracker(since=0, quiet=0)
    assert tracker.observe(1, tasks) is None
    for i in range(8):
        tasks[i].status, tasks[i].ok = DONE, 3
        assert tracker.observe(2 + i, tasks) is None
    for state in tasks[8:]:
        state.status, state.ok = DONE, 3
    summary = tracker.observe(12, tasks[8:])
    assert summary.total == 10 and summary.new_files == 30 and summary.counts["ok"] == 10


def test_removing_the_only_running_row_reports_one_unfinished_task():
    tracker = R.RunTracker(since=0, quiet=0)
    tracker.observe(1, [_task(1)])
    summary = tracker.observe(2, [])
    assert summary.total == 1 and summary.counts["waiting"] == 1
    assert not tracker.active


def test_unclassified_permanent_failure_is_not_claimed_deleted():
    state = _task(1)
    state.status, state.error_kind = FAILED, "permanent"
    for text in ("这个页面不能下载", "需要浏览器指纹组件", "需要登录才能查看", "未找到可下载内容"):
        state.message = text
        why = TD.retry_skip(state, logged_in=False)
        assert why == "manual" and TD.RETRY_SKIP_LABELS[why] == "需手动处理"
        assert not TD.retryable(state, logged_in=False)
