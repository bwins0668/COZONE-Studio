"""v0.50 P7 韧性纯函数：退避封顶、Retry-After 双格式、换链状态与新旧裁决（禁网，单元向量）。"""
from __future__ import annotations

from email.utils import formatdate

from cozone.core import download_resilience as R


def test_refresh_status_set():
    for status in (403, 404, 410, 412):
        assert R.is_refresh_status(status)
    for status in (200, 206, 401, 429, 500, 503, None, "x"):
        assert not R.is_refresh_status(status)
    assert R.is_refresh_status("403")


def test_backoff_exponential_and_cap():
    assert R.backoff_delay(0) == 0.0
    assert R.backoff_delay(-3) == 0.0
    assert R.backoff_delay(1) == 0.8
    assert R.backoff_delay(2) == 1.6
    assert R.backoff_delay(3) == 3.2
    assert R.backoff_delay(4) == 6.4
    assert R.backoff_delay(5) == 12.8
    assert R.backoff_delay(6) == 25.6
    assert R.backoff_delay(7) == 30.0          # capped
    assert R.backoff_delay(100) == 30.0        # no overflow


def test_backoff_custom_base_cap():
    assert R.backoff_delay(3, base=0.02, cap=0.05) == 0.05
    assert R.backoff_delay(1, base=0.02, cap=0.05) == 0.02


def test_parse_retry_after_seconds():
    assert R.parse_retry_after("120") == 120.0
    assert R.parse_retry_after("0") == 0.0
    assert R.parse_retry_after("  30 ") == 30.0
    assert R.parse_retry_after(None) is None
    assert R.parse_retry_after("") is None
    assert R.parse_retry_after("abc") is None
    assert R.parse_retry_after("-5") is None


def test_parse_retry_after_http_date():
    now = 1_000_000_000.0
    future = formatdate(now + 90, usegmt=True)
    assert R.parse_retry_after(future, now=now) == 90.0
    past = formatdate(now - 90, usegmt=True)
    assert R.parse_retry_after(past, now=now) == 0.0      # clamped non-negative


def test_retry_delay_priority_and_caps():
    assert R.retry_delay(5) == 12.8
    assert R.retry_delay(9) == 30.0
    assert R.retry_delay(1, retry_after=200.0) == 120.0   # Retry-After priority, cap 120
    assert R.retry_delay(9, retry_after=5.0) == 5.0       # Retry-After wins even if smaller
    assert R.retry_delay(3, retry_after=-1.0) == 0.0


def test_refresh_decision_keep_and_restart():
    assert R.refresh_decision(1000, 1000) == "keep"
    assert R.refresh_decision(None, 1000) == "keep"       # unknown old total: do not deny
    assert R.refresh_decision(1000, None) == "keep"
    assert R.refresh_decision(0, 0) == "keep"
    assert R.refresh_decision(1000, 2000) == "restart"    # different length: never splice
    assert R.refresh_decision(1000, 1000, old_kind="video", new_kind="video") == "keep"
    assert R.refresh_decision(1000, 1000, old_kind="video", new_kind="audio") == "restart"
    assert R.refresh_decision(None, None, old_kind="hls", new_kind="dash") == "restart"