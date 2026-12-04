from __future__ import annotations

import pytest
import logging
from types import SimpleNamespace

from cozone.core.task_state import RATE_WAIT_MAX, parse_rate_limit_wait


@pytest.mark.parametrize("text,want", [("1h 0min", 3600), ("5h 12min", 18720), ("99h 0min", RATE_WAIT_MAX),
                                       ("1.5 hours", 5400), ("9 minutes", 540), ("30 seconds", 30)])
def test_wait_durations(text, want):
    assert parse_rate_limit_wait(f"Waiting for {text} (rate limit)") == want


@pytest.mark.parametrize("reason", ["429 Too Many Requests", "Too Many Requests"])
def test_http_reason_phrase_is_not_applied_to_instagram(reason):
    line = f"Waiting for 30 seconds ({reason})"
    assert parse_rate_limit_wait(line, platform="pinterest") == 30
    assert parse_rate_limit_wait(line, platform="instagram") is None


def test_actual_gallery_dl_wait_formatter_is_recognized(monkeypatch, caplog):
    from gallery_dl.extractor import common

    monkeypatch.setattr(common.time, "sleep", lambda n: None)
    fake = SimpleNamespace(log=logging.getLogger("v018-wait-formatter"))
    with caplog.at_level(logging.INFO, logger="v018-wait-formatter"):
        common.Extractor.wait(fake, seconds=18720, adjust=0)
    assert "5h 12min" in caplog.messages[-1]
    assert parse_rate_limit_wait(caplog.messages[-1]) == 18720


def test_tumblr_daily_reset_can_wait_more_than_six_hours_without_changing_old_platform_limits():
    line = "Waiting for 43200 seconds (429 Too Many Requests)"
    assert parse_rate_limit_wait(line, platform="tumblr") == 43200
    assert parse_rate_limit_wait(line, platform="pinterest") == RATE_WAIT_MAX
