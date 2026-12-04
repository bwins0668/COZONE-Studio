"""Full-build-only, disposable dynamic resource transport. No Qt imports in the parent.

The helper cannot import Qt until its parent has assigned the original Popen handle
into a strict, kill-on-close Windows Job (no breakaway, aggregate committed-memory
and process-count limits). Every exit, including success, terminates/drains that Job.
Source runs use the installed WebEngine; frozen runs require the *full* marker.

HTTPS wire accounting belongs to the authenticated forward proxy, not to Qt's
interceptor. It counts TLS ciphertext, NOT decompressed HTTPS bodies. Rendered HTML
and IPC have independent caps; the Job caps renderer/decompression memory. A quiet
DOM/network interval is a bounded snapshot, not proof all future JS has completed.
"""
from __future__ import annotations

import base64
import json
import math
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import time

from .resource_models import FetchResponse, ResourceSource
from .resource_transport import ResourceFetchError, _check, _origins, _proxy, _url

TOTAL_TIMEOUT = 25.0
MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_WIRE_BYTES = 8 * 1024 * 1024  # aggregate both directions, including TLS framing
MAX_CONNECTIONS = 12
MAX_REQUESTS = 96
MAX_WORKERS = 2
JOB_MEMORY_BYTES = 1024 * 1024 * 1024
PROCESS_MEMORY_BYTES = 512 * 1024 * 1024
JOB_PROCESS_LIMIT = 16
MAX_IPC_BYTES = 3 * 1024 * 1024
MAX_REQUEST_BYTES = 65536
_ENV_KEYS = ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")
_SLOTS = threading.BoundedSemaphore(MAX_WORKERS)


class _CleanupError(ResourceFetchError):
    """Containment could not be verified; keep that physical capacity reserved."""


def _full_available():
    if not getattr(sys, "frozen", False):
        return  # source developer run; import in the isolated helper is the capability probe
    try:
        marker = Path(sys._MEIPASS, "cozone_variant.txt")
        if marker.read_text(encoding="utf-8").strip().lower() == "full":
            return
    except (AttributeError, OSError):
        pass
    raise ResourceFetchError("动态资源浏览器仅 full 构建可用；lite/未知构建不可用")


def _deadline(value):
    now = time.monotonic()
    if value is None:
        return now + TOTAL_TIMEOUT
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ResourceFetchError("动态资源请求时限无效")
    return min(float(value), now + TOTAL_TIMEOUT)


def _worker_command():
    if getattr(sys, "frozen", False):
        return [sys.executable, "--resource-browser"]
    return [sys.executable, "-s", "-B", "-X", "utf8", "-m", "cozone.core.resource_browser_worker"]


def _resume_owned(process):
    import ctypes
    from ctypes import wintypes
    resume = ctypes.WinDLL("ntdll").NtResumeProcess
    resume.argtypes, resume.restype = [wintypes.HANDLE], ctypes.c_long
    if resume(int(process._handle)) < 0:
        raise ResourceFetchError("动态浏览器原进程无法在 Job 内恢复")


def _environment(root):
    env = os.environ.copy()
    env.pop("TMPDIR", None)
    for key in list(env):
        upper = key.upper()
        if (upper.startswith(("QTWEBENGINE", "CHROME", "CHROMIUM", "PYTHON"))
                or upper in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "QT_LOGGING_RULES",
                             "QT_PLUGIN_PATH", "QML2_IMPORT_PATH", "QT_QPA_PLATFORM", "PYTHONPATH",
                             "PYTHONHOME", "SSLKEYLOGFILE", "NODE_OPTIONS"}):
            del env[key]
    for key in _ENV_KEYS:
        env[key] = str(root)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["QTWEBENGINE_REMOTE_DEBUGGING"] = "0"
    # Keep sandbox enabled: never inherit QTWEBENGINE_DISABLE_SANDBOX or user Chromium flags.
    return env


class _OwnedJob:
    """Mandatory Windows containment; unlike worker_proc._JobObject this never permits breakaway."""

    def __init__(self):
        if os.name != "nt":
            raise ResourceFetchError("动态浏览器需要 Windows 严格 Job 隔离，当前平台失败关闭")
        import ctypes as C
        from ctypes import wintypes as W

        class IO(C.Structure):
            _fields_ = [(n, C.c_ulonglong) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class Basic(C.Structure):
            _fields_ = [("PerProcessUserTimeLimit", C.c_longlong), ("PerJobUserTimeLimit", C.c_longlong),
                        ("LimitFlags", W.DWORD), ("MinimumWorkingSetSize", C.c_size_t),
                        ("MaximumWorkingSetSize", C.c_size_t), ("ActiveProcessLimit", W.DWORD),
                        ("Affinity", C.c_size_t), ("PriorityClass", W.DWORD), ("SchedulingClass", W.DWORD)]

        class Extended(C.Structure):
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", IO),
                        ("ProcessMemoryLimit", C.c_size_t), ("JobMemoryLimit", C.c_size_t),
                        ("PeakProcessMemoryUsed", C.c_size_t), ("PeakJobMemoryUsed", C.c_size_t)]

        class Accounting(C.Structure):
            _fields_ = [(n, C.c_longlong) for n in ("TotalUserTime", "TotalKernelTime", "ThisPeriodTotalUserTime", "ThisPeriodTotalKernelTime")] + [(n, W.DWORD) for n in ("TotalPageFaultCount", "TotalProcesses", "ActiveProcesses", "TotalTerminatedProcesses")]

        self.C, self.Accounting, self.Extended = C, Accounting, Extended
        k = self.k = C.WinDLL("kernel32", use_last_error=True)
        for name, args, result in (
            ("CreateJobObjectW", [C.c_void_p, W.LPCWSTR], W.HANDLE),
            ("SetInformationJobObject", [W.HANDLE, C.c_int, C.c_void_p, W.DWORD], W.BOOL),
            ("QueryInformationJobObject", [W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.c_void_p], W.BOOL),
            ("AssignProcessToJobObject", [W.HANDLE, W.HANDLE], W.BOOL),
            ("TerminateJobObject", [W.HANDLE, W.UINT], W.BOOL),
            ("CloseHandle", [W.HANDLE], W.BOOL),
            ("OpenJobObjectW", [W.DWORD, W.BOOL, W.LPCWSTR], W.HANDLE),
            ("GetCurrentProcess", [], W.HANDLE),
            ("IsProcessInJob", [W.HANDLE, W.HANDLE, C.POINTER(W.BOOL)], W.BOOL),
        ):
            fn = getattr(k, name)
            fn.argtypes, fn.restype = args, result
        self.name = "Local\\COZONE-resource-" + secrets.token_hex(24)
        self.handle = k.CreateJobObjectW(None, self.name)
        if not self.handle:
            raise ResourceFetchError("无法创建动态浏览器 Job")
        info = Extended()
        # JOB_MEMORY | PROCESS_MEMORY | ACTIVE_PROCESS | KILL_ON_JOB_CLOSE; no breakaway flags.
        info.BasicLimitInformation.LimitFlags = 0x200 | 0x100 | 0x8 | 0x2000
        info.BasicLimitInformation.ActiveProcessLimit = JOB_PROCESS_LIMIT
        info.ProcessMemoryLimit, info.JobMemoryLimit = PROCESS_MEMORY_BYTES, JOB_MEMORY_BYTES
        if not k.SetInformationJobObject(self.handle, 9, C.byref(info), C.sizeof(info)):
            self.close()
            raise ResourceFetchError("无法设置动态浏览器 Job 硬限制")
        self.drained = False

    @classmethod
    def verify_current(cls, name):
        # A process may also belong to an outer application/test-runner Job.
        # Query our exact randomly named Job, not QueryInformationJobObject(NULL).
        # Never inherit a Job handle: that would keep KILL_ON_JOB_CLOSE alive after
        # the parent crashes. This query-only handle is closed BEFORE importing Qt.
        from ctypes import wintypes as W
        if not isinstance(name, str) or not name.startswith("Local\\COZONE-resource-") or len(name) > 100:
            raise ResourceFetchError("动态浏览器 helper 缺少专属 Job 身份")
        probe = cls()
        handle = None
        try:
            handle = probe.k.OpenJobObjectW(4, False, name)  # JOB_OBJECT_QUERY only
            member = W.BOOL()
            if (not handle or not probe.k.IsProcessInJob(probe.k.GetCurrentProcess(), handle, probe.C.byref(member))
                    or not member.value):
                raise ResourceFetchError("动态浏览器 helper 不在父进程专属 Job 内")
            info = probe.Extended()
            if not probe.k.QueryInformationJobObject(handle, 9, probe.C.byref(info), probe.C.sizeof(info), None):
                raise ResourceFetchError("动态浏览器 helper 未处于可验证 Job")
            flags = info.BasicLimitInformation.LimitFlags
            required = 0x200 | 0x100 | 0x8 | 0x2000
            if (flags & required != required or flags & (0x800 | 0x1000)
                    or not 0 < info.JobMemoryLimit <= JOB_MEMORY_BYTES
                    or not 0 < info.ProcessMemoryLimit <= PROCESS_MEMORY_BYTES
                    or not 0 < info.BasicLimitInformation.ActiveProcessLimit <= JOB_PROCESS_LIMIT):
                raise ResourceFetchError("动态浏览器 helper Job 限制不满足隔离合同")
        finally:
            try:
                if handle and not probe.k.CloseHandle(handle):
                    raise ResourceFetchError("动态浏览器 helper Job 查询句柄关闭失败")
            finally:
                probe.close()

    def assign(self, process):
        if not self.k.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise ResourceFetchError("无法把动态浏览器分配到严格 Job，拒绝启动 Qt")

    def active(self):
        info = self.Accounting()
        if not self.k.QueryInformationJobObject(self.handle, 1, self.C.byref(info), self.C.sizeof(info), None):
            raise ResourceFetchError("无法验证动态浏览器 Job 清理")
        return info.ActiveProcesses

    def drain(self):
        if not self.k.TerminateJobObject(self.handle, 1):
            raise ResourceFetchError("动态浏览器 Job 终止失败")
        end = time.monotonic() + 5.0
        while self.active():
            if time.monotonic() >= end:
                raise ResourceFetchError("动态浏览器子进程未全部退出")
            time.sleep(.01)
        self.drained = True

    def close(self):
        if self.handle:
            handle, self.handle = self.handle, None
            if not self.k.CloseHandle(handle):
                raise ResourceFetchError("动态浏览器 Job 句柄关闭失败")


def _run_owned(request, stop, deadline):
    process = job = reader = writer = None
    output = bytearray()
    overflow = threading.Event()
    reader_failed = threading.Event()
    writer_failed = threading.Event()
    failure = None
    profile = tempfile.TemporaryDirectory(prefix="og_resource_browser_")
    root = profile.name
    try:
        try:
            job = _OwnedJob()
            kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW | 0x4}  # CREATE_SUSPENDED
            process = subprocess.Popen(_worker_command(), cwd=str(Path(__file__).resolve().parents[2]),
                                       env=_environment(root), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, **kwargs)
            # No module code runs before assignment. Stdin remains a second gate
            # before Qt/proxy/Chromium initialization even after exact-handle resume.
            job.assign(process)
            request = dict(request, _job_name=job.name)
            _resume_owned(process)

            def read_reply():
                try:
                    while True:
                        chunk = process.stdout.read(16384)
                        if not chunk:
                            return
                        if len(output) + len(chunk) > MAX_IPC_BYTES:
                            overflow.set()
                            return
                        output.extend(chunk)
                except (OSError, ValueError):
                    reader_failed.set()

            reader = threading.Thread(target=read_reply, name="resource-browser-ipc", daemon=True)
            reader.start()

            def write_request():
                # A bounded JSON may exceed the Windows pipe capacity. Keep the
                # parent's stop/deadline polling independent of the child's reads.
                try:
                    process.stdin.write(json.dumps(request, ensure_ascii=True).encode("ascii"))
                    process.stdin.close()
                except (OSError, ValueError):
                    writer_failed.set()

            writer = threading.Thread(target=write_request, name="resource-browser-request", daemon=True)
            writer.start()
            while process.poll() is None:
                _check(stop, deadline)
                if overflow.is_set():
                    raise ResourceFetchError("动态浏览器 IPC 超过上限")
                if writer_failed.is_set():
                    raise ResourceFetchError("动态浏览器请求管道写入失败")
                time.sleep(.02)
            reader.join(.5)
            writer.join(.5)
            _check(stop, deadline)
            if writer.is_alive() or writer_failed.is_set():
                raise ResourceFetchError("动态浏览器请求管道未完整结束")
            if reader.is_alive() or overflow.is_set() or reader_failed.is_set():
                raise ResourceFetchError("动态浏览器 IPC 超限或未完整结束")
            if process.returncode != 0:
                # A worker's structured error may still be useful, but never accept ok on nonzero exit.
                try:
                    result = json.loads(output)
                    message = result.get("error") if not result.get("ok") else None
                except (ValueError, TypeError, AttributeError):
                    message = None
                raise ResourceFetchError(str(message or "动态浏览器后台进程异常退出")[:300])
        finally:
            # Cleanup steps are independent: a broken pipe's close must never
            # skip the original process handle or the kill-on-close Job handle.
            if job is not None:
                try:
                    job.drain()  # normal success also kills remaining Chromium descendants
                except Exception:
                    failure = _CleanupError("动态浏览器 Job 清理失败")
                try:
                    # If drain failed, KILL_ON_JOB_CLOSE must happen before any
                    # pipe join/close: a descendant may still own the write end.
                    job.close()
                except Exception:
                    failure = failure or _CleanupError("动态浏览器 Job 句柄关闭失败")
            if process is not None:
                try:
                    if process.poll() is None:
                        process.kill()  # original handle only, including Job assignment failure
                    process.wait(timeout=5)
                except Exception:
                    failure = failure or _CleanupError("动态浏览器原进程回收失败")
            for thread in (reader, writer):
                if thread is not None:
                    try:
                        thread.join(5)
                    except Exception:
                        failure = failure or _CleanupError("动态浏览器 IPC/请求线程回收失败")
                    if thread.is_alive():
                        failure = failure or _CleanupError("动态浏览器 IPC/请求线程未退出")
            if process is not None:
                for stream, owner in ((process.stdin, writer), (process.stdout, reader), (process.stderr, None)):
                    if stream is not None:
                        if owner is not None and owner.is_alive():
                            # BufferedIO.close takes the same lock as read/write.
                            # Never deadlock cleanup on an unverified I/O thread.
                            continue
                        try:
                            stream.close()
                        except Exception:
                            failure = failure or _CleanupError("动态浏览器管道关闭失败")
                try:
                    process._handle.Close()
                except Exception:
                    failure = failure or _CleanupError("动态浏览器原进程句柄关闭失败")
            if failure is not None:
                raise failure
    finally:
        try:
            profile.cleanup()
        except Exception:
            # A directory cleanup error must not hide the containment failure
            # whose type tells fetch_browser to retain the physical capacity.
            if failure is not None:
                raise failure
            raise _CleanupError("动态浏览器临时 profile 清理失败") from None
    return bytes(output)


def fetch_browser(source, url, *, stop=None, deadline=None, proxy_url=None,
                  allowed_origins=(), allow_loopback=False) -> FetchResponse:
    """Render one anonymous document. deadline is absolute time.monotonic().

    No window, daily profile, cookies, credentials, downloads or platform automation.
    Empty allowed_origins pins to the explicitly requested URL's origin. Loopback is
    a fixture capability, not an exemption for private/link-local/mixed DNS answers.
    Response status is Qt's observed HttpStatusCodeDomain status; versions that
    cannot expose a successful HTTP status fail closed rather than inventing 200.
    """
    _full_available()
    deadline = _deadline(deadline)
    _check(stop, deadline)
    if not isinstance(source, ResourceSource) or not source.browser_required:
        raise ResourceFetchError("动态浏览器需要 browser_required 资源库规则")
    normalized = _url(url)
    origins = tuple(sorted(_origins(allowed_origins, normalized[4])))
    _proxy(proxy_url)
    if type(allow_loopback) is not bool:
        raise ResourceFetchError("loopback选项无效")
    request = {"url": normalized[0], "allowed_origins": origins, "proxy_url": proxy_url,
               "allow_loopback": allow_loopback, "timeout": max(.001, deadline - time.monotonic())}
    if len(json.dumps(request, ensure_ascii=True).encode("ascii")) > MAX_REQUEST_BYTES:
        raise ResourceFetchError("动态浏览器请求超过上限")
    if not _SLOTS.acquire(blocking=False):
        raise ResourceFetchError("动态浏览器物理请求槽已满")
    release_slot = True
    try:
        raw = _run_owned(request, stop, deadline)
        _check(stop, deadline)
        result = json.loads(raw)
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise ResourceFetchError(str(result.get("error", "动态浏览器执行失败"))[:300])
        body = base64.b64decode(result["body"], validate=True)
        if len(body) > MAX_HTML_BYTES or _url(result["url"])[4] not in origins:
            raise ResourceFetchError("动态浏览器正文超限或返回了白名单外URL")
        wire_bytes = result.get("wire_bytes")
        if (type(result.get("status")) is not int or not 200 <= result["status"] < 300
                or type(wire_bytes) is not int or not 0 <= wire_bytes <= MAX_WIRE_BYTES):
            raise ResourceFetchError("动态浏览器返回无效状态或流量预算")
        return FetchResponse(result["url"], result["status"], body, {
            "content-type": "text/html; charset=utf-8",
            "x-cozone-browser": "ephemeral-off-record",
            "x-cozone-status": "qt-observed-http-status",
            "x-cozone-wire-bytes": str(result["wire_bytes"]),
            "x-cozone-https-accounting": "tls-ciphertext-not-decompressed-body",
            "x-cozone-completion": "bounded-dom-network-quiet-snapshot",
            "x-cozone-job-active-processes": "0",
        })
    except _CleanupError:
        release_slot = False
        raise
    except ResourceFetchError:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        raise ResourceFetchError("动态浏览器无法启动或返回无效响应") from None
    finally:
        if release_slot:
            _SLOTS.release()


__all__ = ["fetch_browser"]
