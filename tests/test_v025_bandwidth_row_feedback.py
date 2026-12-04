"""Task row and pending display use accepted runtime state without hiding old information."""

import pytest
from PySide6.QtCore import Qt

from cozone.core.models import TaskSpec
from cozone.core.scheduler import TaskState, RUNNING, PAUSED, DONE
from cozone.gui import task_model as TM
from cozone.gui.bandwidth_display import budget_text


@pytest.mark.parametrize("platform", ["bilibili", "bt"])
def test_active_budget_wait_is_visible_in_actual_model_cell_and_tooltip_without_changing_original(platform):
    st = TaskState(
        TaskSpec("https://example.invalid/not-opened", platform, "single", "X:/owned"),
        status=RUNNING,
        message="原平台详情",
    )
    before = TM.info_text(st)
    st.bandwidth_wait = dict(active=True, rate_bps=8, wait_seconds=0)
    model = TM.TaskModel()
    model.upsert(st)
    index = model.index(0, 6)
    shown = model.data(index, Qt.DisplayRole)
    tip = model.data(index, Qt.ToolTipRole)
    assert shown.startswith(before) and "本机带宽等待" in shown and "8 B/s" in shown
    assert "本机带宽等待" in tip and "原平台详情" in tip
    assert "约0" not in shown and "约0" not in tip
    assert st.message == "原平台详情" and st.status == RUNNING
    assert "bandwidth_wait" not in st.to_dict()


@pytest.mark.parametrize(
    "attribute,value",
    [("status", PAUSED), ("status", DONE), ("canceled", True), ("pausing", True), ("stopping", "pause")],
)
def test_stale_wait_never_hides_completed_or_explicit_user_stop(attribute, value):
    st = TaskState(
        TaskSpec("https://example.invalid/not-opened", "bilibili", "single", "X:/owned"),
        status=RUNNING,
        message="保留原控制提示",
    )
    st.bandwidth_wait = dict(active=True, rate_bps=8, wait_seconds=2)
    setattr(st, attribute, value)
    assert "本机带宽等待" not in TM.info_text(st)
    assert "保留原控制提示" in TM.info_text(st)


def test_unlimited_old_workers_can_outnumber_new_width_while_finite_budget_is_pending():
    shown = budget_text(
        dict(
            phase="pending",
            pending=True,
            requested_bps=1024,
            effective_bps=0,
            requested_slots=1,
            slot_limit=1,
            leased_slots=4,
            per_slot_bps=0,
            coverage="仅本窗口媒体",
            reason="等待4个原进程结束",
        )
    )
    assert "待生效" in shown.summary and "当前不限" in shown.summary
    assert "等待4个原进程结束" in shown.detail and "不会自动中断" in shown.detail
