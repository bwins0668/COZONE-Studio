"""A hung controller and a normal failed command must both remain visible."""
import sys

import pytest

from tools.run_validation_phase import execute


@pytest.mark.parametrize("hangs", [False, True])
def test_outer_deadline_preserves_log_and_failure(og_tmp, hangs):
    code = "print('controller evidence', flush=True); " + (
        "import time; time.sleep(60)" if hangs else "raise SystemExit(7)")
    log = og_tmp / "controller.log"
    result = execute([sys.executable, "-c", code], log, deadline=1 if hangs else 15)
    assert result["timed_out"] is hangs
    assert result["exit_code"] != 0
    if not hangs:
        assert result["exit_code"] == 7
    assert result["seconds"] < 15
    assert "controller evidence" in log.read_text("utf-8")
