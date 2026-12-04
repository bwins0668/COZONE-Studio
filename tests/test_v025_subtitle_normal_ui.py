"""Real normal-exit child, two DPRs, small main-window entry and late FnWorker cleanup."""

from pathlib import Path
import json
import os
import subprocess
import sys

import pytest
from tests import bandwidth_evidence as BE


@pytest.mark.parametrize("scale", ["1", "1.5"])
def test_actual_small_window_subtitle_entry_and_normal_lifecycle(scale, og_tmp):
    root = Path(__file__).resolve().parents[1]
    home = og_tmp / "home"
    home.mkdir()
    configured = os.environ.get("OG_V020_E2E_EVIDENCE_DIR")
    out = (Path(configured) if configured else og_tmp) / ("subtitle-ui-" + scale)
    out.mkdir(parents=True, exist_ok=False)
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_SCALE_FACTOR=scale, NO_PROXY="127.0.0.1,localhost")
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "DENO_DIR"):
        env[key] = str(home)
    env["HOMEDRIVE"], env["HOMEPATH"] = home.drive, str(home)[len(home.drive) :]
    env["OG_TEST_HOME"] = str(home)
    command = [
        sys.executable,
        "-B",
        "-X",
        "utf8",
        str(root / "tests/gui_scripts/v025_subtitles_lifecycle.py"),
        "--home",
        str(home),
        "--out",
        str(out),
        "--scale",
        scale,
    ]
    proc = subprocess.Popen(
        command,
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    BE.process_started(proc, "subtitle-ui-" + scale)
    try:
        stdout, stderr = proc.communicate(timeout=35)
        (out / "stdout.log").write_bytes(stdout)
        (out / "stderr.log").write_bytes(stderr)
        report = json.loads((out / "child-report.json").read_text(encoding="utf-8"))
        assert proc.returncode == 0, (report, stderr.decode("utf-8", "replace"))
        assert report["ok"] and report["cleanup"] and report["orphans"] == 0
        assert report["app_exec_return"] == 0 and report["forbidden"] == []
        assert report["entry"]["visible"] and report["entry"]["clickable"]
        assert len(report["states"]) == 4
    finally:
        BE.process_finished(proc, "subtitle-ui-" + scale)
