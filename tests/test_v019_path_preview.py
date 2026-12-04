"""Path descriptions and helper policy without touching user paths."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from cozone.core.path_preview import (
    MAX_WIRE_BYTES, ProbeRequest, ProbeResult, describe_path,
)
from cozone.core.path_preview_worker import WindowsVolumeBackend, inspect


@pytest.mark.parametrize("path,kind", [
    (r"\\server\share\secret", "unc"), (r"\\?\C:\secret", "device"),
    (r"\\.\C:", "device"), (r"C:relative", "relative"),
    ("relative/folder", "relative"), (r"Z:\linked\secret", "drive_path"),
    ("C:/", "drive_root"), ("", "invalid"), ("x\0y", "invalid"),
])
def test_description_is_lexical(monkeypatch, path, kind):
    for name in ("stat", "lstat", "mkdir", "access", "listdir", "scandir"):
        original = getattr(os, name)
        def guarded(candidate, *args, _original=original, **kwargs):
            if str(candidate) == path:
                raise AssertionError("user path accessed during lexical preview")
            return _original(candidate, *args, **kwargs)
        monkeypatch.setattr(os, name, guarded)
    description = describe_path(path, "平台 / 作者", "已知文件夹")
    assert description.kind == kind
    assert description.directory_state == "unchecked" and description.writable is None
    assert description.platform_rule == "平台 / 作者"


class Backend:
    def __init__(self, mapping=r"\Device\HarddiskVolume5"):
        self.target, self.calls = mapping, []

    def mapping(self, root):
        self.calls.append(("mapping", root))
        return self.target

    def space(self, device):
        self.calls.append(("space", device))
        return 20, 100


@pytest.mark.parametrize("path", [r"\\host\share\x", r"\\?\UNC\host\share", "relative", "C:relative"])
def test_helper_never_queries_unc_device_or_relative(path):
    backend = Backend()
    result = inspect(ProbeRequest("a", 1, path, True), backend)
    assert backend.calls == [] and result.state == "unchecked"


@pytest.mark.parametrize("mapping", ["", r"\Device\Mup\host\share", r"\??\C:\elsewhere",
                                     r"\Device\HarddiskVolume5\reparse", r"\Device\LanmanRedirector\host"])
def test_mapped_or_unknown_drive_never_queries_capacity(mapping):
    backend = Backend(mapping)
    result = inspect(ProbeRequest("a", 1, r"Z:\private", True), backend)
    assert backend.calls == [("mapping", "Z:\\")]
    assert result.scope == "none" and result.free_bytes is None


def test_proven_local_device_reports_root_capacity_only():
    backend = Backend()
    request = ProbeRequest("a", 1, r"C:\junction\remote\file", True)
    result = inspect(request, backend)
    assert backend.calls == [("mapping", "C:\\"), ("space", r"\Device\HarddiskVolume5")]
    assert result.state == "volume_metadata" and result.scope == "local_volume_root"
    assert result.free_bytes == 20 and result.total_bytes == 100
    assert result.description.writable is None and result.description.directory_state == "unchecked"
    assert "子目录" in result.limitation
    assert ProbeResult.from_bytes(result.to_bytes()) == result


def test_default_helper_request_does_not_use_backend():
    backend = Backend()
    assert inspect(ProbeRequest("a", 1, "C:\\"), backend).state == "unchecked"
    assert not backend.calls


@pytest.mark.parametrize("change", [
    {"generation": True}, {"path": "x" * 8193}, {"inspect_root": 1}, {"surprise": 1},
])
def test_request_wire_rejects_unbounded_or_wrong_types(change):
    value = json.loads(ProbeRequest("a", 1, "C:\\").to_bytes())
    value.update(change)
    with pytest.raises((ValueError, TypeError)):
        ProbeRequest.from_bytes(json.dumps(value).encode())


@pytest.mark.parametrize("change", [
    {"generation": True}, {"generation": -1}, {"request_id": 3},
    {"checked_at": float("nan")}, {"state": "volume_metadata"},
    {"scope": "local_volume_root"}, {"free_bytes": 12},
    {"description": {"raw": "C:\\", "writable": True}},
])
def test_response_rejects_false_authority_and_invalid_identity(change):
    value = json.loads(ProbeResult("a", 1, describe_path("C:\\")).to_bytes())
    value.update(change)
    with pytest.raises((ValueError, TypeError)):
        ProbeResult.from_bytes(json.dumps(value).encode())


@pytest.mark.parametrize("entry", ["source_file", "frozen_early_dispatch"])
def test_helper_source_isolated_bootstrap_and_no_application_imports(og_tmp, entry):
    script = Path(__file__).parents[1] / "cozone/core/path_preview_worker.py"
    # The wrapper audits imports as well as socket/process/file writes. -I has no PYTHONPATH.
    wrapper = og_tmp / "audit-helper.py"
    wrapper.write_text('''import runpy, sys
def audit(event, args):
    if event == "import" and (args[0].startswith(("PySide6", "cozone.engines", "cozone.gui")) or args[0] in {"cozone.core.settings", "cozone.core.cookies"}):
        raise RuntimeError("forbidden application import")
    if event.startswith("socket.") or event == "subprocess.Popen":
        raise RuntimeError("forbidden network/process")
    if event == "open" and isinstance(args[1], str) and any(c in args[1] for c in "wax+"):
        raise RuntimeError("forbidden file write")
sys.addaudithook(audit)
if sys.argv[2] == "source_file":
    runpy.run_path(sys.argv[1], run_name="__main__")
else:
    from pathlib import Path
    sys.path.insert(0, str(Path(sys.argv[1]).parents[2]))
    sys.frozen = True
    sys.argv = ["COZONE.exe", "--path-preview-helper"]
    from cozone.__main__ import main
    raise SystemExit(main())
''', encoding="utf-8")
    environment = dict(os.environ)
    environment.pop("PYTHONPATH", None)
    request = ProbeRequest("isolated", 7, r"\\not-a-real-host.invalid\share\private", True)
    child = subprocess.run([sys.executable, "-I", "-B", str(wrapper), str(script), entry], cwd=og_tmp,
                           input=request.to_bytes(), capture_output=True, env=environment, timeout=5)
    assert child.returncode == 0, child.stderr.decode(errors="replace")
    result = ProbeResult.from_bytes(child.stdout)
    assert result.request_id == "isolated" and result.reason == "unc" and result.scope == "none"
    oversized = subprocess.run([sys.executable, "-I", "-B", str(script)], cwd=og_tmp,
                              input=b"x" * (MAX_WIRE_BYTES + 1), capture_output=True, env=environment, timeout=5)
    assert oversized.returncode == 2 and oversized.stdout == b""


@pytest.mark.parametrize("case", ["valid_unc", "oversized", "bool_generation"])
def test_windowed_helper_reopens_real_pipe_streams_without_application_imports(og_tmp, child_env, case):
    root = Path(__file__).resolve().parents[1]
    evidence = Path(os.environ.get("OG_V019_PATH_STDIO_EVIDENCE", str(og_tmp / "evidence"))) / case
    evidence.mkdir(parents=True)
    scope = ["cozone/__main__.py", "cozone/core/path_preview.py", "cozone/core/path_preview_worker.py",
             "cozone/core/worker_proc.py", "tests/test_v019_path_preview.py", "tests/test_contracts_v014.py"]

    def source_hashes():
        return {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in scope}

    before = source_hashes()
    wrapper = og_tmp / "windowed-helper.py"
    wrapper.write_text('''import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
imports, stdio_opens, forbidden = [], [], []
def audit(event, args):
    blocked = False
    if event == "import":
        imports.append(args[0])
        blocked = (args[0].startswith(("PySide6", "cozone.engines", "cozone.gui"))
                   or args[0] in {"cozone.core.settings", "cozone.core.cookies"})
    if event.startswith("socket.") or event in {"subprocess.Popen", "os.system", "os.posix_spawn"}:
        blocked = True
    if event == "open":
        if type(args[0]) is int and args[0] in (0, 1, 2):
            stdio_opens.append({"fd": args[0], "mode": args[1]})
        elif isinstance(args[1], str) and any(c in args[1] for c in "wax+"):
            blocked = True
    if blocked:
        forbidden.append(event + ":" + str(args[0])[:120])
        raise RuntimeError("windowed helper attempted application/network/write access")
sys.addaudithook(audit)
# Keep every original stream alive; clearing sys.__stdin__ must not GC-close the real inherited fd 0.
original_streams = (sys.stdin, sys.__stdin__, sys.stdout, sys.__stdout__, sys.stderr, sys.__stderr__)
sys.stdin = sys.__stdin__ = None
sys.stdout = sys.__stdout__ = None
sys.stderr = sys.__stderr__ = None
sys.frozen = True
sys.argv = ["COZONE.exe", "--path-preview-helper"]
from cozone.__main__ import main
code = main()
bad = [name for name in sys.modules if name.startswith(("PySide6", "cozone.engines", "cozone.gui"))
       or name in {"cozone.core.settings", "cozone.core.cookies"}]
record = {"event": "helper-returned", "code": code, "stdin_type": type(sys.stdin).__name__,
          "stdin_has_buffer": hasattr(sys.stdin, "buffer"), "original_streams_retained": len(original_streams),
          "imports": imports, "stdio_opens": stdio_opens, "forbidden_attempts": forbidden,
          "forbidden_loaded_modules": bad}
os.write(2, ("OG_PATH_STDIO " + json.dumps(record) + "\\n").encode())
raise SystemExit(code)
''', encoding="utf-8")
    request = ProbeRequest("windowed-pipe", 17, r"\\not-a-real-host.invalid\share\private", True)
    payload = request.to_bytes()
    if case == "oversized":
        payload = b"x" * (MAX_WIRE_BYTES + 1)
    elif case == "bool_generation":
        invalid = json.loads(payload)
        invalid["generation"] = True
        payload = json.dumps(invalid).encode()
    environment = child_env(og_tmp / "profile")
    environment.pop("PYTHONPATH", None)
    events = [{"event": "before-spawn", "at": time.perf_counter(), "case": case,
               "request_bytes": len(payload), "request_sha256": hashlib.sha256(payload).hexdigest()}]
    process = subprocess.Popen([sys.executable, "-I", "-B", "-X", "utf8", str(wrapper), str(root)],
                               cwd=og_tmp, env=environment, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    events.append({"event": "spawned", "at": time.perf_counter(), "pid": process.pid,
                   "owned_handle": int(process._handle) if hasattr(process, "_handle") else None,
                   "timeout_seconds": 5})
    timed_out = False
    try:
        try:
            output, errors = process.communicate(payload, timeout=5)
        except subprocess.TimeoutExpired:
            timed_out = True
            process.kill()  # The original Popen handle, not a guessed/reused process name or PID.
            output, errors = process.communicate(timeout=2)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2)
    after = source_hashes()
    events.append({"event": "exited", "at": time.perf_counter(), "exit_code": process.returncode,
                   "owned_exit_verified": process.poll() is not None, "timed_out": timed_out,
                   "stdout_bytes": len(output), "stderr_bytes": len(errors), "scope_unchanged": before == after})
    (evidence / "stdout.raw").write_bytes(output)
    (evidence / "stderr.raw").write_bytes(errors)
    for name, value in (("source-before.json", before), ("source-after.json", after)):
        (evidence / name).write_text(json.dumps(value, indent=2), "utf-8")
    (evidence / "events.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events), "utf-8")
    print(json.dumps({"windowed_pipe_evidence": str(evidence), **events[-1]}))
    assert not timed_out and before == after
    lines = errors.splitlines()
    assert len(lines) == 1 and lines[0].startswith(b"OG_PATH_STDIO "), errors
    diagnostic = json.loads(lines[0][len(b"OG_PATH_STDIO "):])
    assert diagnostic["stdin_type"] == "BufferedReader" and not diagnostic["stdin_has_buffer"]
    assert diagnostic["original_streams_retained"] == 6
    assert not diagnostic["forbidden_attempts"] and not diagnostic["forbidden_loaded_modules"]
    assert {item["fd"] for item in diagnostic["stdio_opens"]} == {0, 1, 2}
    if case == "valid_unc":
        assert process.returncode == 0, errors
        result = ProbeResult.from_bytes(output)
        assert (result.request_id, result.generation, result.description.raw) == (
            request.request_id, request.generation, request.path)
        assert (result.state, result.scope, result.reason) == ("unchecked", "none", "unc")
    else:
        assert process.returncode == 2 and output == b"", (process.returncode, output, errors)


def test_windows_backend_queries_pinned_device_not_user_directory(monkeypatch):
    import ctypes
    called = []
    def mapping(root, target, size):
        called.append(("mapping", root))
        target.value = r"\Device\HarddiskVolume5"
        return len(target.value) + 2
    def capacity(root, free, total, all_free):
        called.append(("capacity", root))
        free._obj.value, total._obj.value = 20, 100
        return 1
    class Kernel:
        QueryDosDeviceW = staticmethod(mapping)
        GetDiskFreeSpaceExW = staticmethod(capacity)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: Kernel())
    result = inspect(ProbeRequest("pinned", 4, r"Z:\junction\never-opened", True), WindowsVolumeBackend())
    assert called == [("mapping", "Z:"), ("capacity", "\\\\?\\GLOBALROOT\\Device\\HarddiskVolume5\\")]
    assert result.free_bytes == 20 and result.description.writable is None
