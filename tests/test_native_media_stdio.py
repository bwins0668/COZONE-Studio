"""The real bundled FFmpeg DLL must demonstrate both sides of the capture hazard."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name != "nt", reason="Windows native stderr HANDLE lifetime")
def test_ffmpeg_cached_stderr_reuse_and_retained_handle_control(og_tmp, child_env):
    helper = Path(__file__).parent / "tools" / "native_media_stdio.py"
    rows = {}
    for mode in ("released", "retained"):
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(helper), str(og_tmp / mode), mode],
            capture_output=True, env=child_env(), timeout=30,
        )
        assert result.returncode == 0, (mode, result.stdout, result.stderr)
        rows[mode] = json.loads(result.stdout)
    bad, good = rows["released"], rows["retained"]
    assert bad["original_stderr"] == bad["restored_stderr"]
    assert bad["reused"], bad
    assert bad["sha_before"] != bad["sha_after"], bad
    assert bad["prefix_after"].startswith("AFTER_CAPTURE_RELEASE_NATIVE_LOG"), bad
    assert bad["integrity"] == "DatabaseError: file is not a database", bad
    assert bad["capture"] == "BEFORE_CAPTURE_RELEASE\n", bad
    assert good["original_stderr"] == good["restored_stderr"]
    assert not good["reused"], good
    assert good["sha_before"] == good["sha_after"], good
    assert good["integrity"] == [["ok"]], good
    assert good["capture"] == "BEFORE_CAPTURE_RELEASE\nAFTER_CAPTURE_RELEASE_NATIVE_LOG\n", good
