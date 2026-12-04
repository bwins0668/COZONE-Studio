"""T: owned-browser deadline, teardown, and logical request budget regressions."""
from __future__ import annotations

import io
import json
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from cozone.core import resource_browser as B
from cozone.core.resource_transport import ResourceFetchError
from tests.test_v026_resource_browser import browser, reply, server
from tests.test_v026_resource_browser import jobs as jobs


def test_stalled_request_reader_cannot_hold_parent_past_deadline(monkeypatch, jobs):
    original = B.subprocess.Popen
    processes, errors = [], []

    def record(*args, **kwargs):
        process = original(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(B.subprocess, "Popen", record)
    code = "import time; time.sleep(30)"  # never consumes the >pipe-capacity request
    monkeypatch.setattr(B, "_worker_command", lambda: [B.sys.executable, "-B", "-c", code])

    def run():
        try:
            B._run_owned({"payload": "x" * 60000}, None, time.monotonic() + .4)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        thread.join(3)
        assert not thread.is_alive(), "request-pipe write must obey the original deadline"
        assert len(errors) == 1 and isinstance(errors[0], ResourceFetchError)
        assert "总时限" in str(errors[0])
    finally:
        # A failing pre-fix run still reaps the exact original child; no PID lookup.
        for process in processes:
            if process.poll() is None:
                process.kill()
        thread.join(6)
        assert not thread.is_alive()
    assert processes and all(process.returncode is not None for process in processes)
    assert all(process._handle.closed for process in processes)


def test_stream_close_failure_still_closes_original_process_and_job(monkeypatch):
    events = []

    class BadOutput(io.BytesIO):
        def close(self):
            if self.closed:
                return
            events.append("stdout-close")
            super().close()
            raise OSError("fixture close failure")

    class Handle:
        def Close(self):
            events.append("process-close")

    class Process:
        def __init__(self, *_a, **_k):
            self.stdin, self.stdout, self.stderr = io.BytesIO(), BadOutput(b"{}"), None
            self._handle, self.returncode = Handle(), 0

        def poll(self):
            return self.returncode

        def wait(self, timeout):
            events.append("wait")
            return 0

    class Job:
        name = "fixture"

        def assign(self, _process):
            events.append("assign")

        def drain(self):
            events.append("drain")

        def close(self):
            events.append("job-close")

    monkeypatch.setattr(B, "_OwnedJob", Job)
    monkeypatch.setattr(B.subprocess, "Popen", Process)
    monkeypatch.setattr(B, "_resume_owned", lambda _: None, raising=False)
    with pytest.raises(ResourceFetchError, match="关闭|清理"):
        B._run_owned({}, None, time.monotonic() + 3)
    assert "wait" in events
    assert "process-close" in events
    assert "job-close" in events


def test_logical_request_budget_is_independent_of_connection_count():
    # No forwarding connection is needed to exhaust the logical budget. The real
    # interceptor fixture below separately proves that Chromium invokes it.
    from cozone.core import resource_browser_worker as W
    proxy = W._ForwardProxy(("http://127.0.0.1:1",), time.monotonic() + 3, allow_loopback=True)
    try:
        for _ in range(B.MAX_REQUESTS):
            proxy.note_request()
        with pytest.raises(ResourceFetchError, match="逻辑请求总数"):
            proxy.note_request()
        assert "逻辑请求总数" in proxy.error
        assert proxy.requests == 0
    finally:
        proxy.listener.close()


def test_request_budget_is_applied_by_real_webengine_interceptor(monkeypatch, jobs):
    code = ("from cozone.core import resource_browser as B, resource_browser_worker as W; "
            "B.MAX_REQUESTS=3; raise SystemExit(W.worker_main())")
    monkeypatch.setattr(B, "_worker_command", lambda: [B.sys.executable, "-B", "-X", "utf8", "-c", code])
    page = """<script>Promise.all(Array.from({length:8},(_,i)=>fetch('/item?'+i)))
      .catch(()=>{});</script>"""
    with server(lambda h: reply(h, page if h.path == "/" else "item")) as (url, _):
        with pytest.raises(ResourceFetchError, match="逻辑请求总数"):
            browser(url)


def test_slow_same_origin_navigation_cannot_pair_old_dom_with_new_url(jobs):
    def route(h):
        if h.path == "/next":
            time.sleep(1.8)
            reply(h, "<div>NEXT_DOCUMENT_READY</div>")
        else:
            reply(h, """<div>PREVIOUS_DOCUMENT</div><script>
              setTimeout(()=>location.href='/next',120);</script>""")

    with server(route) as (url, seen):
        result = browser(url)
    assert result.url == url + "/next"
    assert "<div>NEXT_DOCUMENT_READY</div>" in result.text
    assert "PREVIOUS_DOCUMENT" not in result.text
    assert any(path == "/next" for path, _ in seen)


@pytest.mark.parametrize("wire_bytes", [-1, True, 1.5, float("nan"), None])
def test_worker_wire_accounting_requires_nonnegative_integer(monkeypatch, wire_bytes):
    response = {"ok": True, "status": 200, "url": "http://127.0.0.1/", "body": "", "wire_bytes": wire_bytes}
    monkeypatch.setattr(B, "_run_owned", lambda *_: json.dumps(response).encode("ascii"))
    with pytest.raises(ResourceFetchError, match="流量预算"):
        browser("http://127.0.0.1/")


def test_original_process_is_suspended_until_job_assignment(monkeypatch, jobs):
    popen, resume, assign = B.subprocess.Popen, B._resume_owned, B._OwnedJob.assign
    events, processes = [], []

    def create(*args, **kwargs):
        assert kwargs["creationflags"] & 0x4
        process = popen(*args, **kwargs)
        processes.append(process)
        events.append(("created-suspended", process.pid))
        return process

    def assigned(job, process):
        assign(job, process)
        assert job.active() == 1
        events.append(("assigned", process.pid))

    def resumed(process):
        assert events[-1] == ("assigned", process.pid)
        resume(process)
        events.append(("resumed-original", process.pid))

    monkeypatch.setattr(B.subprocess, "Popen", create)
    monkeypatch.setattr(B._OwnedJob, "assign", assigned)
    monkeypatch.setattr(B, "_resume_owned", resumed)
    code = "import sys; sys.stdin.buffer.read(); sys.stdout.write('{}')"
    monkeypatch.setattr(B, "_worker_command", lambda: [B.sys.executable, "-B", "-c", code])
    assert B._run_owned({}, None, time.monotonic() + 5) == b"{}"
    assert [name for name, _ in events] == ["created-suspended", "assigned", "resumed-original"]
    assert processes[0].returncode == 0 and processes[0]._handle.closed


def test_temp_cleanup_error_cannot_release_unverified_job_capacity(monkeypatch, tmp_path):
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(B, "_SLOTS", slots)

    class Temp:
        name = str(tmp_path)

        def __init__(self, **_):
            pass

        def __enter__(self):
            return self.name

        def __exit__(self, *_):
            self.cleanup()

        def cleanup(self):
            raise OSError("fixture directory cleanup failure")

    class Handle:
        def Close(self):
            pass

    class Process:
        def __init__(self, *_a, **_k):
            self.stdin, self.stdout, self.stderr = io.BytesIO(), io.BytesIO(b"{}"), None
            self._handle, self.returncode = Handle(), 0

        def poll(self):
            return self.returncode

        def wait(self, timeout):
            return 0

    class Job:
        name = "fixture"

        def assign(self, _process):
            pass

        def drain(self):
            raise ResourceFetchError("fixture Job drain failure")

        def close(self):
            pass

    monkeypatch.setattr(B.tempfile, "TemporaryDirectory", Temp)
    monkeypatch.setattr(B, "_OwnedJob", Job)
    monkeypatch.setattr(B.subprocess, "Popen", Process)
    monkeypatch.setattr(B, "_resume_owned", lambda _: None, raising=False)
    with pytest.raises(ResourceFetchError):
        browser("http://127.0.0.1/")
    assert not slots.acquire(blocking=False)


def test_short_chained_timers_complete_without_background_coalescing(jobs):
    def route(h):
        if h.path == "/api":
            time.sleep(.15)
            reply(h, '{"title":"CHAINED_JS_EXECUTED"}')
        else:
            reply(h, """<div id='result'>pending</div><script>
              setTimeout(()=>setTimeout(async()=>{
                const response=await fetch('/api');const data=await response.json();
                document.querySelector('#result').textContent=data.title;
              },120),120);</script>""")

    with server(route) as (url, seen):
        result = browser(url)
    assert '<div id="result">CHAINED_JS_EXECUTED</div>' in result.text
    assert any(path == "/api" for path, _ in seen)


def test_logical_request_dispatch_prevents_premature_quiet(monkeypatch):
    from cozone.core import resource_browser_worker as W
    now = [10.0]
    monkeypatch.setattr(W, "time", SimpleNamespace(monotonic=lambda: now[0]))
    proxy = W._ForwardProxy(("http://127.0.0.1:1",), 20.0, allow_loopback=True)
    try:
        now[0] += W.QUIET_SECONDS + .1
        assert proxy.quiet()
        proxy.note_request()  # intercepted, before authentication/socket startup
        assert proxy.active_http == 0
        assert not proxy.quiet()
        now[0] += W.QUIET_SECONDS + .1
        assert proxy.quiet()
    finally:
        proxy.listener.close()


def test_owned_child_ignores_inherited_tmpdir(monkeypatch, tmp_path, jobs):
    poison = tmp_path / "outside-owned-browser-profile"
    poison.mkdir()
    monkeypatch.setenv("TMPDIR", str(poison))
    original = B.subprocess.Popen
    expected, processes = [], []

    def record(*args, **kwargs):
        expected.append(Path(kwargs["env"]["TEMP"]))
        process = original(*args, **kwargs)
        processes.append(process)
        return process

    code = ("import sys,json,tempfile,os,pathlib;sys.stdin.buffer.read();"
            "inner=pathlib.Path(tempfile.mkdtemp(prefix='browser_profile_fixture_'));"
            "sentinel=inner/'owned-sentinel';sentinel.write_bytes(b'owned fixture');"
            "print(json.dumps(dict(root=tempfile.gettempdir(),tmpdir=os.environ.get('TMPDIR'),"
            "inner=str(inner),created=sentinel.is_file())))")
    monkeypatch.setattr(B.subprocess, "Popen", record)
    monkeypatch.setattr(B, "_worker_command", lambda: [B.sys.executable, "-B", "-X", "utf8", "-c", code])
    response = json.loads(B._run_owned({}, None, time.monotonic() + 5))
    assert response["tmpdir"] is None
    assert Path(response["root"]).resolve() == expected[0].resolve()
    assert response["created"] is True
    assert Path(response["inner"]).resolve().is_relative_to(expected[0].resolve())
    assert not Path(response["inner"]).exists()
    assert not expected[0].exists()
    assert len(processes) == 1 and processes[0].returncode == 0 and processes[0]._handle.closed


_FROZEN_HOOK_CHILD = r'''
import importlib,importlib.util,json,os,runpy,sys
from pathlib import Path
from cozone.core import resource_browser as B,resource_browser_worker as W
request=json.loads(sys.stdin.buffer.read())
B._OwnedJob.verify_current(request['_job_name'])
hook,fake_modules=sys.argv[1:3]
sys.path.insert(0,fake_modules)
sys._MEIPASS=str(Path(importlib.util.find_spec('PySide6').origin).parent.parent)
sys.frozen=True
sys.argv=['COZONE.exe','--resource-browser']
phase='preload';events=[];original_import=importlib.import_module
def tracked_import(name,*args,**kwargs):
    if name.startswith('PySide6.Qt'):
        events.append(dict(module=name,phase=phase,profile={k:os.environ.get(k) for k in B._ENV_KEYS},
                           flags=os.environ.get('QTWEBENGINE_CHROMIUM_FLAGS')))
    return original_import(name,*args,**kwargs)
importlib.import_module=tracked_import
if request.get('preload'):
    importlib.import_module(request['preload'])
phase='hook'
runpy.run_path(hook,run_name='__owned_runtime_hook_probe__')
after_hook=sorted(n for n in sys.modules if n.startswith('PySide6.Qt'))
inner=Path(os.environ['TEMP'])/'inner_qt_profile';inner.mkdir()
before={k:os.environ.get(k) for k in (*B._ENV_KEYS,'QTWEBENGINE_CHROMIUM_FLAGS')}
phase='prepare';error=None
try:W._prepare_qt_environment(str(inner),42424)
except Exception as exc:error=type(exc).__name__+': '+str(exc)
after={k:os.environ.get(k) for k in (*B._ENV_KEYS,'QTWEBENGINE_CHROMIUM_FLAGS')}
core=sys.modules.get('PySide6.QtCore')
print(json.dumps(dict(qt_after_hook=after_hook,qt_after_prepare=sorted(n for n in sys.modules if n.startswith('PySide6.Qt')),
                     events=events,error=error,inner=str(inner),environment_before=before,environment_after=after,
                     application_absent=core is None or core.QCoreApplication.instance() is None),ensure_ascii=True))
'''


def _frozen_hook_probe(monkeypatch, preload=None):
    import importlib.util
    root = Path(__file__).resolve().parents[1]
    fake_modules = Path(importlib.util.find_spec("PyInstaller").origin).parent / "fake-modules"
    hook = root / "pyi_hooks" / "rthooks" / "pyi_rth_pyside6_og.py"
    monkeypatch.setattr(B, "_worker_command", lambda: [B.sys.executable, "-B", "-X", "utf8", "-c",
                                                     _FROZEN_HOOK_CHILD, str(hook), str(fake_modules)])
    original, processes = B.subprocess.Popen, []

    def record(*args, **kwargs):
        process = original(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(B.subprocess, "Popen", record)
    result = json.loads(B._run_owned({"preload": preload}, None, time.monotonic() + 8))
    assert len(processes) == 1 and processes[0].returncode == 0 and processes[0]._handle.closed
    return result


def test_frozen_hook_defers_real_qtcore_until_isolated_worker_environment(monkeypatch, jobs):
    result = _frozen_hook_probe(monkeypatch)
    assert result["qt_after_hook"] == [], result
    assert result["error"] is None, result
    assert result["qt_after_prepare"] == ["PySide6.QtCore"], result
    assert result["application_absent"] is True
    assert result["events"], result
    for event in result["events"]:
        assert event["phase"] == "prepare", result
        assert all(value == result["inner"] for value in event["profile"].values()), result
        assert "--proxy-server=http://127.0.0.1:42424" in event["flags"], result
        assert "--disable-quic" in event["flags"], result


@pytest.mark.parametrize("preload", ["PySide6.QtCore", "PySide6.QtGui"])
def test_frozen_hook_still_refuses_real_qt_preload_before_environment_changes(monkeypatch, jobs, preload):
    result = _frozen_hook_probe(monkeypatch, preload)
    assert "隔离必须在导入 Qt 前建立" in result["error"], result
    assert result["environment_after"] == result["environment_before"], result
    assert result["application_absent"] is True


@pytest.mark.parametrize(("argv", "configure"), [
    (["COZONE.exe"], True),
    (["COZONE.exe", "--selfcheck"], True),
    (["COZONE.exe", "--worker"], True),
    (["COZONE.exe", "--native-probe", "bt"], False),
    (["COZONE.exe", "--resource-browser"], False),
])
def test_runtime_hook_preserves_other_entry_modes(monkeypatch, tmp_path, argv, configure):
    import runpy
    calls = []
    helpers = ModuleType("_pyi_rth_utils")
    helpers.prepend_path_to_environment_variable = lambda path, key: calls.append(("path", path, key))
    helpers.qt = SimpleNamespace(
        ensure_single_qt_bindings_package=lambda binding: calls.append(("binding", binding)),
        create_embedded_qt_conf=lambda binding, path: calls.append(("conf", binding, path)))
    monkeypatch.setitem(B.sys.modules, "_pyi_rth_utils", helpers)
    monkeypatch.setattr(B.sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(B.sys, "argv", argv)
    monkeypatch.setenv("QT_PLUGIN_PATH", "prior-plugin-path")
    monkeypatch.setenv("QML2_IMPORT_PATH", "prior-qml-path")
    hook = Path(__file__).resolve().parents[1] / "pyi_hooks" / "rthooks" / "pyi_rth_pyside6_og.py"
    runpy.run_path(str(hook), run_name="__owned_runtime_hook_branch_test__")
    assert calls[:2] == [("binding", "PySide6"), ("path", str(tmp_path), "PATH")]
    expected = [("conf", "PySide6", str(tmp_path / "PySide6"))] if configure else []
    assert calls[2:] == expected
