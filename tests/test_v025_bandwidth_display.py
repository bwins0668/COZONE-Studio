"""Unexecuted external GUI draft: DTO rendering and user-visible state semantics."""
from types import MappingProxyType

import pytest

from cozone.gui.bandwidth_display import budget_text, local_wait_text


def snapshot(**changes):
    state = dict(phase="applied", requested_bps=1024, effective_bps=1024,
                 requested_slots=2, slot_limit=2, leased_slots=1, per_slot_bps=512,
                 pending=False, reason="", coverage="媒体数据平均速率；API/协议/上传不在范围内")
    state.update(changes)
    return MappingProxyType(state)


def test_pending_never_claims_target_applied_or_changes_snapshot():
    state = snapshot(phase="pending", pending=True, requested_bps=1, requested_slots=4)
    before = dict(state)
    shown = budget_text(state)
    assert "待生效" in shown.summary and "1 B/s" in shown.summary
    assert "当前1.0 KiB/s" in shown.summary and "不会自动中断" in shown.detail
    assert "API/协议/上传不在范围内" in shown.detail
    assert dict(state) == before


@pytest.mark.parametrize("state", [None, {}, snapshot(pending=True), snapshot(per_slot_bps=0),
                                  snapshot(effective_bps=True), snapshot(leased_slots=3)])
def test_unconfirmed_or_inconsistent_status_cannot_look_applied(state):
    assert budget_text(state).summary == "全局媒体上限：状态待确认"


def test_zero_is_unlimited_but_positive_sub_kib_share_is_visible():
    unlimited = snapshot(phase="off", requested_bps=0, effective_bps=0, per_slot_bps=0)
    assert budget_text(unlimited).summary == "全局媒体上限：不限"
    assert "1 B/s" in budget_text(snapshot(requested_bps=1, effective_bps=1,
                                          requested_slots=1, slot_limit=1, leased_slots=1,
                                          per_slot_bps=1)).detail


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1, True, "5"])
def test_invalid_wait_cannot_turn_into_a_countdown(value):
    assert local_wait_text(dict(active=True, rate_bps=1, wait_seconds=value)) == ""


def test_local_wait_is_not_platform_rate_limit_or_unknown_zero():
    assert local_wait_text(dict(active=True, rate_bps=1, wait_seconds=0.25)).startswith("本机带宽等待")
    assert local_wait_text(dict(active=True, rate_bps=0, wait_seconds=1)) == ""
    assert local_wait_text(dict(active=False, rate_bps=1, wait_seconds=1)) == ""


def test_bt_unknown_remaining_wait_never_claims_zero_seconds_or_completion():
    text = local_wait_text(dict(active=True, rate_bps=1024, wait_seconds=0))
    assert text == "本机带宽等待（上限 1.0 KiB/s）"
    assert "秒" not in text and "完成" not in text


def test_applied_budget_still_exposes_global_wait_reason_separately():
    shown = budget_text(snapshot(leased_slots=2, reason="等待总带宽名额"))
    assert "全局媒体上限" in shown.summary and "待生效" not in shown.summary
    assert "等待总带宽名额" in shown.detail
