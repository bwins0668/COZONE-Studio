"""Four fresh, normally exiting Qt children: both themes and actual DPR 1/1.5."""
from __future__ import annotations

import hashlib
import json
import os
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tests" / "gui_scripts" / "v023_library_organize_visual.py"


@pytest.mark.parametrize("appearance", ["light", "dark"])
@pytest.mark.parametrize("scale", ["1", "1.5"], ids=["dpr1", "dpr1.5"])
def test_fixed_library_scope_visual_child_exits_normally(og_tmp, child_env, appearance, scale):
    name = f"v023-library-{appearance}-dpr{scale}"
    destination = Path(os.environ.get("OG_V023_EVIDENCE_DIR", str(og_tmp))) / name
    destination.mkdir(parents=True, exist_ok=False)
    home = og_tmp / "child-home"
    appdata = home / "AppData" / "Roaming"
    local = home / "AppData" / "Local"
    temporary = home / "tmp"
    for path in (appdata, local, temporary, home / "deno"):
        path.mkdir(parents=True, exist_ok=True)
    drive, tail = os.path.splitdrive(str(home))
    env = child_env(appdata, USERPROFILE=str(home), HOME=str(home), LOCALAPPDATA=str(local),
                    TEMP=str(temporary), TMP=str(temporary), HOMEDRIVE=drive, HOMEPATH=tail,
                    OG_TEST_HOME=str(home), DENO_DIR=str(home / "deno"), OG_VISITOR="0", OG_BT_LOOPBACK="1",
                    QT_QPA_PLATFORM="offscreen", QT_SCALE_FACTOR=scale,
                    QT_SCALE_FACTOR_ROUNDING_POLICY="PassThrough", PYTHONNOUSERSITE="1",
                    PYTHONDONTWRITEBYTECODE="1", PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1",
                    HTTP_PROXY="", HTTPS_PROXY="", ALL_PROXY="", NO_PROXY="localhost,127.0.0.1,::1")
    for key in ("QT_SCREEN_SCALE_FACTORS", "QT_DEVICE_PIXEL_RATIO", "QT_AUTO_SCREEN_SCALE_FACTOR",
                "QT_ENABLE_HIGHDPI_SCALING", "QT_FONT_DPI"):
        env.pop(key, None)
    command = [sys.executable, "-B", "-X", "utf8", str(SCRIPT), "--home", str(home),
               "--out", str(destination), "--theme", appearance, "--scale", scale]
    record = dict(command=command, cwd=str(ROOT), timeout=60, theme=appearance, requested_scale=scale,
                  isolation={key: env[key] for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA",
                             "TEMP", "TMP", "HOMEDRIVE", "HOMEPATH", "QT_QPA_PLATFORM", "QT_SCALE_FACTOR")},
                  timed_out=False, killed=False, reaped=False, process_handle_closed=None)
    started = time.perf_counter()
    with subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
        handle = getattr(process, "_handle", None)
        record.update(pid=process.pid, original_process_handle=int(handle) if handle is not None else None)
        try:
            stdout, stderr = process.communicate(timeout=record["timeout"])
        except subprocess.TimeoutExpired:
            record["timed_out"] = True
            process.kill()
            record["killed"] = True
            stdout, stderr = process.communicate(timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
                record["killed"] = True
                process.wait(timeout=10)
            record.update(exit_code=process.returncode, reaped=process.poll() is not None,
                          seconds=time.perf_counter() - started)
        if handle is not None:
            handle.Close()
            record["process_handle_closed"] = bool(handle.closed)
    (destination / "stdout.log").write_bytes(stdout)
    (destination / "stderr.log").write_bytes(stderr)
    record.update(stdout_sha256=hashlib.sha256(stdout).hexdigest(), stderr_sha256=hashlib.sha256(stderr).hexdigest())
    (destination / "process.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", "utf-8")
    assert not record["timed_out"] and record["exit_code"] == 0, (
        f"visual child did not exit normally: {record}\n{stdout.decode('utf-8', 'replace')}\n"
        f"{stderr.decode('utf-8', 'replace')}")
    assert record["reaped"] and (os.name != "nt" or record["process_handle_closed"])
    report = json.loads((destination / "child-report.json").read_text(encoding="utf-8"))
    assert report["ok"] and report["app_exec_return"] == 0 and report["cleanup_complete"]
    assert report["home_before"] == report["home_after"] and not report["forbidden_attempts"]
    assert report["orphans"] == 0 and report["sqlite_closed"] and report["dialog_shutdown"]
    assert report["worker_count"] == 2 and all(worker["finished"] for worker in report["workers"])
    assert all(worker["original_handle"] for worker in report["workers"])
    assert report["scale"] == float(scale) and report["theme"] == appearance
    assert "V023 LIBRARY VISUAL NORMAL EXIT" in stdout.decode("utf-8")
    assert set(report["screens"]) == {"720x480", "420x480"}
    assert {path.name for path in destination.glob("*.png")} == {"720x480.png", "420x480.png"}
    for size, screen in report["screens"].items():
        data = (destination / (size + ".png")).read_bytes()
        assert data[:8] == b"\x89PNG\r\n\x1a\n"
        physical = list(struct.unpack(">II", data[16:24]))
        expected = [round(value * float(scale)) for value in screen["logical"]]
        assert screen["logical"] == [int(value) for value in size.split("x")]
        assert screen["dpr"] == float(scale) and physical == screen["physical"] == expected
        assert screen["ctrl_end"] and screen["cursor_visible"] and screen["literal"]
        assert {"apply", "check", "retry", "close"} <= set(screen["tab_reached"])
        assert all(button["fits"] and button["text_fits"] for button in screen["buttons"].values())
