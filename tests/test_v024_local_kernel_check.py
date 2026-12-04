"""DRAFT: pure DTO checks plus real installed-kernel child checks; never execute now."""
from __future__ import annotations

from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from cozone.core.local_kernel_check import (KernelCheckContext, KernelExpectation, KernelObservation, KernelSourcePin,
    LocalCallCheck, LocalKernelCheckRequest, LocalKernelCheckResponse)


def diagnostic_directory(og_tmp):
    base = os.environ.get("OG_V024_KERNEL_EVIDENCE_DIR")
    path = Path(base) / og_tmp.name if base else og_tmp / "kernel-evidence"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _run_evidenced(command, request, env, evidence, label):
    directory = evidence / label
    directory.mkdir(exist_ok=False)
    payload = request.to_bytes()
    (directory / "request.json").write_bytes(payload)
    started = time.perf_counter()
    try:
        process = subprocess.run(command, input=payload, capture_output=True, timeout=20, env=env,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as error:
        (directory / "stdout.bin").write_bytes(error.stdout or b"")
        (directory / "stderr.log").write_bytes(error.stderr or b"")
        (directory / "process.json").write_text(json.dumps(dict(command=command, timed_out=True,
            seconds=time.perf_counter() - started, timeout=20)) + "\n", "utf-8")
        raise
    (directory / "stdout.bin").write_bytes(process.stdout)
    (directory / "stderr.log").write_bytes(process.stderr)
    record = dict(command=command, exit_code=process.returncode, timed_out=False, timeout=20,
                  seconds=time.perf_counter() - started, request_sha256=hashlib.sha256(payload).hexdigest(),
                  stdout_sha256=hashlib.sha256(process.stdout).hexdigest(),
                  stderr_sha256=hashlib.sha256(process.stderr).hexdigest(),
                  isolation={key: env.get(key) for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")})
    (directory / "process.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", "utf-8")
    try:
        response = LocalKernelCheckResponse.from_bytes(process.stdout)
    except Exception:
        pass  # raw stdout/exit remain authoritative; original assertions follow
    else:
        (directory / "response.json").write_text(json.dumps(asdict(response), ensure_ascii=False, indent=2) + "\n", "utf-8")
    print("V024_LOCAL_KERNEL_EVIDENCE " + str(directory), file=sys.stderr, flush=True)
    return process


def context(app_root, key="local-fixture", kernels=("gallery_dl", "yt_dlp")):
    return KernelCheckContext(key, "a" * 64, "b" * 64, "", "c" * 64, str(app_root),
                              tuple(KernelExpectation(name) for name in kernels))


def test_real_ytdlp_calls_with_frozen_style_roots_without_ambient_plugin_discovery(og_tmp, child_env):
    """Source-equivalent root layout regression; never claims a compiled EXE pass."""
    root = Path(__file__).resolve().parents[1]
    code = (
        "import sys; from pathlib import Path; "
        f"sys.path.insert(0, {str(root)!r}); "
        "site = Path(sys.prefix) / 'Lib/site-packages'; "
        "sys.frozen = True; sys._MEIPASS = str(site); sys.prefix = str(site); "
        "from cozone.core.local_kernel_check_worker import main; raise SystemExit(main())"
    )
    assert_real_helper_calls(og_tmp, child_env, ("yt_dlp",),
                            command=[sys.executable, "-I", "-B", "-X", "utf8", "-c", code],
                            expected_source="frozen")


def test_diagnostic_keeps_exception_without_reading_unavailable_frozen_source(monkeypatch):
    import io
    import linecache
    from cozone.core import local_kernel_check_worker as worker

    stream = io.StringIO()
    lookups = []

    def deny_source_line(*args, **kwargs):
        lookups.append(args)
        raise RuntimeError("local_kernel_unrelated_read_forbidden")

    def actual_failure():
        raise RuntimeError("owned interface diagnostic failure")

    checks = []
    with monkeypatch.context() as guarded:
        guarded.setattr(linecache, "getline", deny_source_line)
        guarded.setattr(worker, "_DIAGNOSTIC_STREAM", stream)
        worker._call(checks, "owned_local_interface", actual_failure)
    assert len(checks) == 1 and checks[0].state == "failed"
    diagnostic = stream.getvalue()
    assert "owned_local_interface" in diagnostic
    assert "RuntimeError: owned interface diagnostic failure" in diagnostic
    assert "actual_failure" in diagnostic
    assert lookups == [], "formatting diagnostics must not request source files outside the read boundary"


def test_request_is_strict_and_all_source_evidence_identity_fields_match(og_tmp):
    request = LocalKernelCheckRequest("own-request", 4, context(og_tmp), True)
    assert LocalKernelCheckRequest.from_bytes(request.to_bytes()) == request
    response = LocalKernelCheckResponse.failure(request, "unknown", "source_changed")
    assert response.matches(request)
    for name, value in (("platform_key", "other"), ("declaration_sha256", "d" * 64),
                        ("registry_sha256", "d" * 64), ("evidence_sha256", "d" * 64),
                        ("source_fingerprint", "d" * 64), ("record_sha256", "d" * 64)):
        assert not response.matches(replace(request, context=replace(request.context, **{name: value})))
    raw = json.loads(request.to_bytes())
    raw["generation"] = True
    with pytest.raises(ValueError):
        LocalKernelCheckRequest.from_bytes(json.dumps(raw).encode())
    raw = json.loads(request.to_bytes())
    raw["context"]["unexpected"] = "not allowed"
    with pytest.raises(ValueError):
        LocalKernelCheckRequest.from_bytes(json.dumps(raw).encode())


def test_passed_cannot_omit_a_requested_kernel_or_fake_all_checks_with_empty_observations(og_tmp):
    request = LocalKernelCheckRequest("own-request", 1, context(og_tmp), True)
    observation = KernelObservation("gallery_dl", "fixture-version", "builtin", "fixture-origin", "a" * 64,
                                     (LocalCallCheck("fixture_transport_only", "passed"),))
    response = replace(LocalKernelCheckResponse.failure(request, "passed", "local_calls"),
                       observations=(observation,))
    assert not response.matches(request)
    with pytest.raises(ValueError):
        LocalKernelCheckResponse.failure(request, "passed", "local_calls").to_bytes()


def test_source_pin_and_record_are_part_of_the_request_identity(og_tmp):
    pin = KernelSourcePin("gallery_dl", "owned-source", "a" * 64, "builtin")
    original = context(og_tmp, kernels=("gallery_dl",))
    pinned = replace(original, pins=(pin,), record_sha256="b" * 64)
    request = LocalKernelCheckRequest("pinned", 1, pinned, True)
    response = LocalKernelCheckResponse.failure(request, "unknown", "source_changed")
    assert not response.matches(replace(request, context=replace(pinned, pins=(replace(pin, fingerprint="d" * 64),))))
    assert not response.matches(replace(request, context=original))


def assert_real_helper_calls(og_tmp, child_env, kernels, *, command=None, expected_source=None):
    """Actual helper/kernel interface evidence, separate from fake transport tests."""
    home = og_tmp / "source-profile"
    appdata = home / "AppData/Roaming"
    local, temporary = home / "AppData/Local", home / "tmp"
    for path in (appdata / "COZONE/cookies", local, temporary):
        path.mkdir(parents=True, exist_ok=True)
    cookie = appdata / "COZONE/cookies/do-not-read.txt"
    cookie.write_bytes(b"owned sentinel: never an account or real cookie")
    before = {str(p.relative_to(home)): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in home.rglob("*") if p.is_file()}
    request = LocalKernelCheckRequest("real-source-snapshot", 1, context(appdata / "COZONE", kernels=kernels), True, "snapshot")
    script = Path(__file__).parents[1] / "cozone/core/local_kernel_check_worker.py"
    drive, tail = os.path.splitdrive(str(home))
    env = child_env(appdata, HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(local),
                    TEMP=str(temporary), TMP=str(temporary), HOMEDRIVE=drive, HOMEPATH=tail,
                    PYTHONDONTWRITEBYTECODE="1")
    command = command or [sys.executable, "-I", "-B", "-X", "utf8", str(script)]
    evidence = diagnostic_directory(og_tmp)
    snapshot_process = _run_evidenced(command, request, env, evidence, "snapshot")
    assert snapshot_process.returncode == 0, snapshot_process.stderr.decode("utf-8", "replace")
    snapshot = LocalKernelCheckResponse.from_bytes(snapshot_process.stdout)
    assert snapshot.matches(request) and snapshot.state == "snapshot"
    pins = tuple(KernelSourcePin(o.name, o.origin, o.fingerprint, o.source) for o in snapshot.observations)
    request = replace(request, request_id="real-local-calls", phase="check",
                      context=replace(request.context, record_sha256=snapshot.record_sha256, pins=pins))
    process = _run_evidenced(command, request, env, evidence, "check")
    assert process.returncode == 0, process.stderr.decode("utf-8", "replace")
    response = LocalKernelCheckResponse.from_bytes(process.stdout)
    assert response.matches(request) and response.state == "passed", response
    assert {item.name for item in response.observations} == set(kernels)
    for item in response.observations:
        assert item.version and item.fingerprint and item.origin
        if expected_source is not None:
            assert item.source == expected_source
        assert all(check.state == "passed" for check in item.checks)
        names = {check.name for check in item.checks}
        assert "cozone_existing_compat_names" in names
        if item.name == "gallery_dl":
            assert "gallery_config_roundtrip" in names and "gallery_job_path_construct_without_run" in names
        else:
            assert "ytdlp_local_extract_process_prepare_no_download" in names
    after = {str(p.relative_to(home)): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in home.rglob("*") if p.is_file()}
    assert before == after and cookie.read_bytes().startswith(b"owned sentinel")
    assert not (appdata / "COZONE/extractors").exists(), "active inspection must not initialize an update directory"


@pytest.mark.parametrize("kernels", [("gallery_dl",), ("yt_dlp",)])
def test_real_helper_calls_installed_kernel_without_network_or_account_access(og_tmp, child_env, kernels):
    assert_real_helper_calls(og_tmp, child_env, kernels)


def test_real_helper_rejects_current_record_changed_between_snapshot_and_calls(og_tmp, child_env):
    home = og_tmp / "source-profile"
    appdata, local, temporary = home / "AppData/Roaming", home / "AppData/Local", home / "tmp"
    for path in (appdata / "COZONE/extractors", local, temporary):
        path.mkdir(parents=True, exist_ok=True)
    record = appdata / "COZONE/extractors/current.json"
    record.write_bytes(b"{}")
    drive, tail = os.path.splitdrive(str(home))
    env = child_env(appdata, HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(local),
                    TEMP=str(temporary), TMP=str(temporary), HOMEDRIVE=drive, HOMEPATH=tail)
    request = LocalKernelCheckRequest("record-snapshot", 1,
        context(appdata / "COZONE", kernels=("gallery_dl",)), True, "snapshot")
    command = [sys.executable, "-I", "-B", "-X", "utf8",
               str(Path(__file__).parents[1] / "cozone/core/local_kernel_check_worker.py")]
    first = subprocess.run(command, input=request.to_bytes(), capture_output=True, timeout=20, env=env,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert first.returncode == 0, first.stderr
    snapshot = LocalKernelCheckResponse.from_bytes(first.stdout)
    assert snapshot.matches(request) and snapshot.state == "snapshot"
    pins = tuple(KernelSourcePin(o.name, o.origin, o.fingerprint, o.source) for o in snapshot.observations)
    record.write_bytes(b'{"owned_unrelated_record_change": true}')
    request = replace(request, request_id="record-check", phase="check",
        context=replace(request.context, record_sha256=snapshot.record_sha256, pins=pins))
    second = subprocess.run(command, input=request.to_bytes(), capture_output=True, timeout=20, env=env,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert second.returncode == 0, second.stderr
    response = LocalKernelCheckResponse.from_bytes(second.stdout)
    assert response.matches(request) and response.state == "unknown" and response.reason == "source_changed"
    assert response.observations == (), "record change must stop before local kernel calls"
    assert record.read_bytes() == b'{"owned_unrelated_record_change": true}'


def _minimal_lifecycle_child(og_tmp, child_env, mode):
    home = og_tmp / "lifecycle-home"
    appdata, local, temporary = home / "AppData/Roaming", home / "AppData/Local", home / "tmp"
    for path in (appdata, local, temporary, home / "deno"):
        path.mkdir(parents=True, exist_ok=True)
    evidence = diagnostic_directory(og_tmp) / ("minimal-" + mode)
    evidence.mkdir(exist_ok=False)
    drive, tail = os.path.splitdrive(str(home))
    env = child_env(appdata, HOME=str(home), USERPROFILE=str(home), LOCALAPPDATA=str(local),
                    TEMP=str(temporary), TMP=str(temporary), HOMEDRIVE=drive, HOMEPATH=tail,
                    DENO_DIR=str(home / "deno"), OG_TEST_HOME=str(home), OG_VISITOR="0",
                    QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1", HTTP_PROXY="", HTTPS_PROXY="", ALL_PROXY="")
    script = Path(__file__).parents[1] / "tests/gui_scripts/v024_kernel_lifecycle_minimal.py"
    command = [sys.executable, "-B", "-X", "utf8", str(script), "--mode", mode,
               "--home", str(home), "--out", str(evidence)]
    record = dict(command=command, mode=mode, timeout=30, timed_out=False, killed=False,
                  reaped=False, process_handle_closed=None)
    started = time.perf_counter()
    with subprocess.Popen(command, cwd=Path(__file__).parents[1], env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
        handle = getattr(process, "_handle", None)
        record.update(pid=process.pid, original_handle=int(handle) if handle is not None else None)
        try:
            stdout, stderr = process.communicate(timeout=30)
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
    (evidence / "stdout.log").write_bytes(stdout)
    (evidence / "stderr.log").write_bytes(stderr)
    record.update(stdout_sha256=hashlib.sha256(stdout).hexdigest(), stderr_sha256=hashlib.sha256(stderr).hexdigest())
    (evidence / "process.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", "utf-8")
    assert record["exit_code"] == 0 and not record["timed_out"], (record, str(evidence), stderr.decode("utf-8", "replace"))
    assert record["reaped"] and (os.name != "nt" or record["process_handle_closed"])
    report = json.loads((evidence / "child-report.json").read_text("utf-8"))
    assert report["ok"] and report["close_pump_completed"] and report["cleanup_complete"]
    assert report["app_exec_return"] == 0 and report["home_before"] == report["home_after"]
    assert not report["forbidden_attempts"]
    assert "V024 MINIMAL LIFECYCLE NORMAL EXIT" in stdout.decode("utf-8")
    if mode == "binding-idle":
        assert report["controller_statistics"]["started"] == 0
        assert report["controller_statistics"]["closed"] and not report["controller_statistics"]["thread_alive"]
    if mode.startswith("active-"):
        assert report["controller_statistics"]["started"] == report["helper_count"] == 2
        assert report["controller_statistics"]["max_active"] == 1
        assert report["active_terminal"] == ["unknown"]
        assert all(item["reaped"] for item in report["helpers"])
        assert os.name != "nt" or all(item["handle_closed"] for item in report["helpers"])


def test_minimal_hidden_support_only_closes_and_pumps_in_normal_child(og_tmp, child_env):
    _minimal_lifecycle_child(og_tmp, child_env, "support-only")


def test_minimal_idle_binding_without_request_closes_and_pumps_in_normal_child(og_tmp, child_env):
    _minimal_lifecycle_child(og_tmp, child_env, "binding-idle")


def test_minimal_active_binding_two_phase_close_after_scope_return_normal_child(og_tmp, child_env):
    _minimal_lifecycle_child(og_tmp, child_env, "active-binding")


def test_minimal_active_transport_without_binding_close_after_scope_return_normal_child(og_tmp, child_env):
    _minimal_lifecycle_child(og_tmp, child_env, "active-without-binding")


def _digest_fixture(og_tmp):
    root = og_tmp / "source-tree"
    (root / "a-dir").mkdir(parents=True)
    (root / "z-dir").mkdir()
    # Explicit original walk order: root files, then sorted child directories.
    entries = [("__init__.py", b"value = 1\n"), ("raw.pyc", b"\x00\xffbytecode\x00"),
               ("a-dir/blob.resource", bytes(range(256)) * 31), ("z-dir/no-extension", b"raw-resource")]
    for name, body in entries:
        (root / name).write_bytes(body)
    return root, entries


def _expected_digest(entries):
    digest = hashlib.sha256()
    for name, body in entries:
        digest.update(name.encode())
        digest.update(hashlib.sha256(body).hexdigest().encode())
    return digest.hexdigest()


def test_source_digest_matches_original_order_and_reopens_raw_pyc_resources_with_same_stat(og_tmp):
    from cozone.core import local_kernel_check_worker as worker

    root, entries = _digest_fixture(og_tmp)
    original = _expected_digest(entries)
    assert worker.source_digest(root) == original
    for relative in ("raw.pyc", "a-dir/blob.resource"):
        path = root / relative
        before = path.stat()
        old = path.read_bytes()
        changed = bytes([old[0] ^ 1]) + old[1:]
        path.write_bytes(changed)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        mutated = [(name, changed if name == relative else body) for name, body in entries]
        assert worker.source_digest(root) == _expected_digest(mutated) != original
        path.write_bytes(old)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert worker.source_digest(root) == original


@pytest.mark.parametrize("limit", ["files", "bytes"])
def test_source_digest_refuses_over_budget_file_before_it_is_opened(og_tmp, monkeypatch, limit):
    from cozone.core import local_kernel_check_worker as worker

    root = og_tmp / "source-tree"
    root.mkdir()
    path = root / "blocked.bin"
    path.write_bytes(b"oversize")
    opened = []
    monkeypatch.setattr(worker, "_file_hash", lambda p: opened.append(str(p)))
    monkeypatch.setattr(worker, "MAX_SOURCE_FILES" if limit == "files" else "MAX_SOURCE_BYTES", 0)
    with pytest.raises(ValueError, match="source_budget"):
        worker.source_digest(root)
    assert opened == []


def test_source_digest_real_outside_junction_is_never_opened(og_tmp, monkeypatch):
    from cozone.core import local_kernel_check_worker as worker

    root, outside = og_tmp / "source-tree", og_tmp / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "private.bin").write_bytes(b"must never be opened")
    link = root / "escape"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    opened = []
    monkeypatch.setattr(worker, "_file_hash", lambda p: opened.append(str(p)))
    try:
        with pytest.raises(ValueError, match="source_symlink"):
            worker.source_digest(root)
        assert opened == []
    finally:
        if os.name == "nt":
            link.rmdir()  # unlink only this owned junction; never recurse into its target
        else:
            link.unlink()
    assert (outside / "private.bin").read_bytes() == b"must never be opened"


def test_source_digest_four_real_readers_are_bounded_ordered_and_joined(og_tmp, monkeypatch):
    import threading
    from cozone.core import local_kernel_check_worker as worker

    root = og_tmp / "source-tree"
    root.mkdir()
    entries = [(f"{i:02}.data", bytes([i]) * (i + 1)) for i in range(13)]
    for name, body in entries:
        (root / name).write_bytes(body)
    original = worker._file_hash
    gate, four = threading.Event(), threading.Event()
    lock = threading.Lock()
    readers, seen, active, peak = [], [], [0], [0]

    def read(path):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            readers.append(threading.current_thread())
            seen.append(path.name)
            if active[0] == 4:
                four.set()
        try:
            assert gate.wait(5), "parent did not release the owned reader barrier"
            return original(path)
        finally:
            with lock:
                active[0] -= 1

    monkeypatch.setattr(worker, "_file_hash", read)
    result, errors = [], []

    def digest():
        try:
            result.append(worker.source_digest(root))
        except BaseException as error:
            errors.append(error)

    caller = threading.Thread(target=digest)
    caller.start()
    try:
        assert four.wait(5), "four actual hashing readers did not arrive"
        assert peak[0] == 4 and len(seen) == 4
    finally:
        gate.set()
        caller.join(10)
    assert not caller.is_alive() and not errors
    assert result == [_expected_digest(entries)]
    assert peak[0] == 4 and active[0] == 0
    assert sorted(seen) == [name for name, _ in entries]
    assert all(not thread.is_alive() for thread in readers)


def test_source_digest_reader_failure_propagates_and_joins_its_scope(og_tmp, monkeypatch):
    import threading
    from cozone.core import local_kernel_check_worker as worker

    root, _ = _digest_fixture(og_tmp)
    original = worker._file_hash
    readers = []
    error = OSError("owned source read failed")

    def read(path):
        readers.append(threading.current_thread())
        if path.name == "raw.pyc":
            raise error
        return original(path)

    monkeypatch.setattr(worker, "_file_hash", read)
    with pytest.raises(OSError) as caught:
        worker.source_digest(root)
    assert caught.value is error
    assert readers and all(not thread.is_alive() for thread in readers)


def test_source_digest_growth_after_admission_is_refused_before_open(og_tmp, monkeypatch):
    from cozone.core import local_kernel_check_worker as worker

    root = og_tmp / "source-tree"
    root.mkdir()
    path = root / "growing.bin"
    path.write_bytes(b"a")
    original = worker._source_file_hash
    opened = []

    def grow_before_reader(file, directory, size):
        file.write_bytes(b"exceeds the admitted budget")
        return original(file, directory, size)

    monkeypatch.setattr(worker, "MAX_SOURCE_BYTES", 1)
    monkeypatch.setattr(worker, "_source_file_hash", grow_before_reader)
    monkeypatch.setattr(worker, "_file_hash", lambda file: opened.append(str(file)))
    with pytest.raises(ValueError, match="source_changed"):
        worker.source_digest(root)
    assert opened == []


def test_source_digest_frozen_executable_hash_is_still_appended(og_tmp, monkeypatch):
    from cozone.core import local_kernel_check_worker as worker

    root, entries = _digest_fixture(og_tmp)
    executable = og_tmp / "owned-frozen.exe"
    executable.write_bytes(b"static bytes only; never executed")
    expected = hashlib.sha256()
    for name, body in entries:
        expected.update(name.encode())
        expected.update(hashlib.sha256(body).hexdigest().encode())
    expected.update(hashlib.sha256(executable.read_bytes()).hexdigest().encode())
    with monkeypatch.context() as patch:
        patch.setattr(sys, "frozen", True, raising=False)
        patch.setattr(sys, "executable", str(executable))
        actual = worker.source_digest(root)
    assert actual == expected.hexdigest()
