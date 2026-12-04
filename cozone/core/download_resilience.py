"""P7 下载韧性的纯函数内核：退避、Retry-After 解析、换链状态判定与新旧一致性裁决。

原创实现，仅取协议事实（HTTP 403/404/410/412 过期语义、Retry-After 秒数/HTTP-date 两种格式）。
不依赖网络，全部可单元向量验证；调度核心调用这些函数做决策，字节搬运仍走既有安全 transport。
"""
from __future__ import annotations

from email.utils import parsedate_to_datetime
from typing import Optional

REFRESH_STATUS = (403, 404, 410, 412)
BACKOFF_BASE = 0.8
BACKOFF_CAP = 30.0
RETRY_AFTER_CAP = 120.0


def is_refresh_status(status) -> bool:
    """该 HTTP 状态是否属于「直链过期/被拒，可尝试一次换链」的集合。"""
    try:
        return int(status) in REFRESH_STATUS
    except (TypeError, ValueError):
        return False


def backoff_delay(failures: int, *, base: float = BACKOFF_BASE, cap: float = BACKOFF_CAP) -> float:
    """连续无进展失败次数 → 0.8×2^(n-1) 秒，封顶 30s；n<=0 不等待。"""
    if failures <= 0:
        return 0.0
    exponent = min(failures - 1, 60)          # 2**60 已远超封顶，避免大整数溢出
    return min(base * (2 ** exponent), cap)


def parse_retry_after(value, *, now: Optional[float] = None) -> Optional[float]:
    """Retry-After 头 → 非负秒数；支持整数秒与 HTTP-date 两种格式，无效返回 None。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return float(int(text))
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    import time
    from datetime import timezone
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    reference = time.time() if now is None else now
    return max(0.0, when.timestamp() - reference)


def retry_delay(failures: int, *, retry_after: Optional[float] = None,
                base: float = BACKOFF_BASE, cap: float = BACKOFF_CAP,
                retry_cap: float = RETRY_AFTER_CAP) -> float:
    """Retry-After 优先（封顶 120s）；否则指数退避（封顶 30s）。"""
    if retry_after is not None:
        return min(max(0.0, retry_after), retry_cap)
    return backoff_delay(failures, base=base, cap=cap)


def refresh_decision(old_total, new_total, *, old_kind=None, new_kind=None) -> str:
    """换链后裁决：kind 变化或新旧总长不等 → ``restart``（全部重来，绝不拼接）；否则 ``keep``（保留已下分片）。

    总长未知（None/0）时不否定保留——与既有 .part「尺寸一致才续传」一致。
    """
    if old_kind and new_kind and old_kind != new_kind:
        return "restart"
    if old_total and new_total and int(old_total) != int(new_total):
        return "restart"
    return "keep"