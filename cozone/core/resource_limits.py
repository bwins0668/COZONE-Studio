"""Per-resource BT cap intent, enforced again at the worker trust boundary."""
from __future__ import annotations

MAX_RESOURCE_KIB = 1024 * 1024


class ResourceLimitError(ValueError):
    pass


def apply_bt_resource_limit(options: dict) -> dict:
    """Never silently convert a malformed explicit cap into an unlimited task.

    Without the new optional intent, preserve the existing dictionary and its
    exact legacy semantics. A stricter current BT/global limit still wins.
    """
    if "resource_down_kb" not in options:
        return options
    cap = options["resource_down_kb"]
    if type(cap) is not int or not 1 <= cap <= MAX_RESOURCE_KIB:
        raise ResourceLimitError("资源搜索任务的限速值无效，请重新选择限速后添加")
    current = options.get("down_kb", 0)
    if type(current) is not int or current < 0:
        current = 0
    return dict(options, down_kb=min(current, cap) if current else cap)
