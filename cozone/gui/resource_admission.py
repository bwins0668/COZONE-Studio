"""Shared prepared-task admission without editor consumption or UI side effects."""
from __future__ import annotations

from ..core.task_state import PRIORITY_NORMAL
from .bulk_input import paste_key


def admit_prepared(scheduler, spec, *, past=None, intent_id="", editor_key=None):
    """Return (status, reason, task_id); the scheduler owns the final race check.

    The caller still owns route validation, BT notice/file selection and a current
    intent. This small common step deliberately knows nothing about the editor.
    """
    requested_key = paste_key(spec.url) if editor_key is None else editor_key
    if past is not None:
        past_url = past.spec.url
        result = scheduler.readmit_done(past, expected_url=past_url, options=spec.options,
                                       priority=PRIORITY_NORMAL, intent_id=intent_id)
        if result.outcome == "requeued":
            return "requeued", "", result.task_id
        if result.outcome == "existing":
            if paste_key(result.url) == requested_key:
                return "already_queued", "该链接已由其他操作加入队列", result.task_id
            return "busy_other_page", "同账号的另一页面已在队列中，完成后再加本页", result.task_id
        return "cancelled", "历史任务已改变，本次未加入；原链接已保留，请再次开始", result.task_id
    result = scheduler.admit(spec, intent_id=intent_id)
    if result.created:
        return "added", "", result.task_id
    if paste_key(result.url) == requested_key:
        return "already_queued", "该链接已由其他操作加入队列", result.task_id
    return "busy_other_page", "同账号的另一页面已在队列中，完成后再加本页", result.task_id
