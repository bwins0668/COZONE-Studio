"""Independent kernel boundaries; real child refusals and an unknown-version wire oracle.

No transport fixture claims actual kernel compatibility. Run only under the
suite's existing owned-profile and network guards.
"""
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from cozone.core.local_kernel_check import (
    KernelCheckContext, KernelExpectation, KernelObservation, LocalCallCheck,
    LocalKernelCheckRequest, LocalKernelCheckResponse,
)


def _request(app_root):
    context = KernelCheckContext("youtube", "a" * 64, "b" * 64, "", "c" * 64,
                                 str(app_root), (KernelExpectation("yt_dlp"),))
    return LocalKernelCheckRequest("independent-source-boundary", 1, context, True, "snapshot")


def _owned_environment(og_tmp, child_env):
    home = og_tmp / "owned-profile"
    appdata = home / "AppData/Roaming"
    local, scratch = home / "AppData/Local", home / "tmp"
    for path in (appdata / "COZONE", local, scratch):
        path.mkdir(parents=True, exist_ok=True)
    drive, tail = os.path.splitdrive(str(home))
    env = child_env(appdata, HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(local),
                    TEMP=str(scratch), TMP=str(scratch), HOMEDRIVE=drive, HOMEPATH=tail,
                    PYTHONDONTWRITEBYTECODE="1")
    return appdata / "COZONE", env


def _run(request, env):
    script = Path(__file__).resolve().parents[1] / "cozone/core/local_kernel_check_worker.py"
    process = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(script)],
                             input=request.to_bytes(), capture_output=True, timeout=20, env=env,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert process.returncode == 0, process.stderr.decode("utf-8", "replace")
    response = LocalKernelCheckResponse.from_bytes(process.stdout)
    assert response.matches(request)
    return response


def test_unknown_actual_version_cannot_enter_a_passed_wire_response(og_tmp):
    request = _request(og_tmp / "owned-app")
    observation = KernelObservation("yt_dlp", "?", "builtin", "owned-origin", "d" * 64,
                                    (LocalCallCheck("actual_local_calls", "passed"),))
    response = replace(LocalKernelCheckResponse.failure(request, "passed", "local_calls"),
                       observations=(observation,))
    wire = json.dumps({"version": 1, **asdict(response)}).encode("utf-8")
    with pytest.raises(ValueError):
        LocalKernelCheckResponse.from_bytes(wire)


def test_real_helper_refuses_foreign_app_root_before_loading_any_kernel(og_tmp, child_env):
    app_root, env = _owned_environment(og_tmp, child_env)
    foreign = og_tmp / "unrelated-application"
    record = foreign / "extractors/current.json"
    record.parent.mkdir(parents=True)
    # Invalid JSON would turn a mistaken read into a different error response.
    record.write_bytes(b"owned sentinel, not a kernel record")
    before = hashlib.sha256(record.read_bytes()).hexdigest()
    response = _run(_request(foreign), env)
    assert response.state == "unknown" and response.reason == "app_source_changed"
    assert response.observations == ()
    assert hashlib.sha256(record.read_bytes()).hexdigest() == before
    assert not (app_root / "extractors").exists()


def test_real_helper_refuses_record_directory_escape_without_importing_foreign_code(og_tmp, child_env):
    app_root, env = _owned_environment(og_tmp, child_env)
    extractors = app_root / "extractors"
    extractors.mkdir()
    foreign = app_root / "unrelated/yt_dlp"
    foreign.mkdir(parents=True)
    sentinel = og_tmp / "foreign-code-was-imported"
    # This owned fake source is outside extractors. It must never execute.
    init = foreign / "__init__.py"
    init.write_text(f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('bad')\n", "utf-8")
    record = extractors / "current.json"
    record.write_text(json.dumps({"yt_dlp": {"status": "ok", "dir": "../unrelated"}}), "utf-8")
    before = (record.read_bytes(), init.read_bytes())
    response = _run(_request(app_root), env)
    assert response.state in {"unknown", "error"} and response.observations == ()
    assert (record.read_bytes(), init.read_bytes()) == before
    assert not sentinel.exists()
