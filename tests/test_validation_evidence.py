"""The diagnostic channel must preserve failures and identify a genuinely stuck test."""
import json
import os
import subprocess
import sys

import pytest


@pytest.mark.skipif(os.name != "nt", reason="Windows native HANDLE and FFmpeg evidence")
def test_two_workers_keep_native_output_and_stable_handles(og_tmp, child_env):
    test_file = og_tmp / "test_native_evidence_case.py"
    test_file.write_text('''
import ctypes, json, os
from pathlib import Path
import pytest
import PySide6

@pytest.mark.parametrize("case", range(4))
def test_case(case):
    kernel = ctypes.WinDLL("kernel32")
    kernel.GetStdHandle.argtypes = [ctypes.c_ulong]
    kernel.GetStdHandle.restype = ctypes.c_void_p
    handles = [kernel.GetStdHandle(ctypes.c_ulong(n).value) for n in (-11, -12)]
    os.write(1, ("NATIVE_STDOUT_" + str(case) + "\\n").encode())
    os.write(2, ("NATIVE_STDERR_" + str(case) + "\\n").encode())
    dll = ctypes.CDLL(str(next(Path(PySide6.__file__).parent.glob("avutil-*.dll"))))
    dll.av_log.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p]
    dll.av_log_set_level(32)
    dll.av_log(None, 32, ("FFMPEG_" + str(case) + "\\n").encode())
    os.write(2, ("HANDLES " + json.dumps(handles) + "\\n").encode())
    print("PYTHON_SENTINEL_" + str(case))
    assert False, "intentional report sentinel"
''', "utf-8")
    evidence = og_tmp / "evidence"
    env = child_env(og_tmp / "profile")
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["PYTEST_XDIST_WORKER"] = "gw_inherited_parent"
    result = subprocess.run([sys.executable, "-X", "utf8", "-m", "pytest", "-q", "-p", "xdist.plugin",
        "-p", "tests.tools.validation_evidence", "--capture=sys", "-n", "2", "--max-worker-restart=0",
        f"--og-evidence-dir={evidence}", str(test_file)], cwd=og_tmp, env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45)
    assert result.returncode == 1, (result.stdout, result.stderr)
    native_logs = list(evidence.glob("gw*.native.log"))
    assert len(native_logs) == 2
    combined = ""
    for path in native_logs:
        native = path.read_text("utf-8")
        handles = [json.loads(line.removeprefix("HANDLES ")) for line in native.splitlines()
                   if line.startswith("HANDLES ")]
        assert len(handles) == 2 and len({tuple(pair) for pair in handles}) == 1, native
        combined += native
    for case in range(4):
        for channel in ("NATIVE_STDOUT_", "NATIVE_STDERR_", "FFMPEG_"):
            assert f"{channel}{case}\n" in combined, combined
        assert f"PYTHON_SENTINEL_{case}" in result.stdout, result.stdout


@pytest.mark.parametrize("fails", [False, True])
def test_evidence_reports_collection_and_real_outcome(og_tmp, child_env, fails):
    test_file = og_tmp / "test_diagnostic_case.py"
    test_file.write_text(f"def test_case():\n    assert {not fails}\n", "utf-8")
    evidence = og_tmp / "evidence"
    env = child_env(og_tmp / "profile")
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["PYTEST_XDIST_WORKER"] = "gw_inherited_parent"
    result = subprocess.run([sys.executable, "-X", "utf8", "-m", "pytest", "-q", "-p",
        "tests.tools.validation_evidence", "--og-evidence-dir", str(evidence), str(test_file)],
        cwd=og_tmp, env=env, capture_output=True, timeout=30)
    assert result.returncode == int(fails), (result.stdout, result.stderr)
    records = [json.loads(line) for line in next(evidence.glob("*.jsonl")).read_text("utf-8").splitlines()]
    configure = next(row for row in records if row["event"] == "configure")
    assert configure["worker"] == "master" and configure["native_log"] is None
    assert len(next(row for row in records if row["event"] == "collection")["nodeids"]) == 1
    call = next(row for row in records if row["event"] == "report" and row["when"] == "call")
    assert call["outcome"] == ("failed" if fails else "passed")
    if fails:
        assert "assert False" in call["failure"]


@pytest.mark.parametrize("phase", ["call", "teardown"])
def test_stuck_case_exits_and_keeps_uncaptured_stack(og_tmp, child_env, phase):
    test_file = og_tmp / "test_stalled_case.py"
    code = ("import time\ndef test_stalled():\n    time.sleep(20)\n" if phase == "call" else
            "import time\ndef test_stalled():\n    assert False\ndef teardown_function():\n    time.sleep(20)\n")
    test_file.write_text(code, "utf-8")
    evidence = og_tmp / "evidence"
    env = child_env(og_tmp / "profile")
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    result = subprocess.run([sys.executable, "-X", "utf8", "-m", "pytest", "-q", "-p",
        "tests.tools.validation_evidence", "--og-evidence-dir", str(evidence), "--og-case-timeout", "1",
        str(test_file)], cwd=og_tmp, env=env, capture_output=True, timeout=20)
    assert result.returncode != 0
    stack = next(evidence.glob("*.trace.log")).read_text("utf-8")
    assert ("test_stalled" if phase == "call" else "teardown_function") in stack
    records = [json.loads(line) for line in next(evidence.glob("*.jsonl")).read_text("utf-8").splitlines()]
    assert any(row["event"] == phase and "test_stalled" in row["nodeid"] for row in records)
    assert not any(row["event"] == "session_finish" for row in records)
