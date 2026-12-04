"""Actual settings entry/save/cancel/write failure in a normal-exit isolated Qt child."""

from pathlib import Path
import json
import os
import subprocess
import sys

from tests import bandwidth_evidence as BE

ROOT = Path(__file__).resolve().parents[1]


def test_actual_settings_budget_save_cancel_write_failure_and_runtime_commit_boundary(og_tmp):
    home = og_tmp / "profile"
    home.mkdir()
    configured = os.environ.get("OG_V020_E2E_EVIDENCE_DIR")
    out = Path(configured) / "settings-flow" if configured else og_tmp / "evidence"
    out.mkdir(parents=True, exist_ok=False)
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_SCALE_FACTOR="1", NO_PROXY="127.0.0.1,localhost")
    for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "DENO_DIR"):
        env[name] = str(home)
    env["HOMEDRIVE"], env["HOMEPATH"] = home.drive, str(home)[len(home.drive) :]
    env["OG_TEST_HOME"] = str(home)
    command = [
        sys.executable,
        "-B",
        "-X",
        "utf8",
        str(ROOT / "tests/gui_scripts/v025_bandwidth_settings_flow.py"),
        "--home",
        str(home),
        "--out",
        str(out),
    ]
    proc = subprocess.Popen(
        command,
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    BE.process_started(proc, "settings-flow")
    try:
        stdout, stderr = proc.communicate(timeout=45)
        (out / "stdout.log").write_bytes(stdout)
        (out / "stderr.log").write_bytes(stderr)
        report = json.loads((out / "child-report.json").read_text(encoding="utf-8"))
        assert proc.returncode == 0, (report, stderr.decode("utf-8", "replace"))
        assert report["ok"] and report["cleanup"] and report["orphans"] == 0
        assert report["app_exec_return"] == 0 and not report["forbidden"]
        assert report["saved_and_reloaded"] and report["cancel_kept_saved_bytes"]
        assert report["write_failed_and_rolled_back"]
        assert all(value["global_download_kb"] == 9 for value in report["during_failed_save"])
    finally:
        BE.process_finished(proc, "settings-flow")
