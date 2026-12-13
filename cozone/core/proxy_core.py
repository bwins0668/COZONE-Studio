"""Search-only Mihomo owner: verified bytes, suspended launch, strict Job, epochs.

No system proxy, environment proxy, TUN, controller API, health check or subscription
upload. Importing/constructing a manager never starts a process or creates files.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import ctypes
from ctypes import wintypes as wt
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

from .proxy_secrets import private_directory, private_write
from .proxy_store import ProxyStore, ProxyStoreError
from .proxy_subscriptions import ProxyNode, ProxySubscriptionError, validate_node, validate_url

# Distribution candidate is COZONE's isolated self-build from clean upstream
# v1.19.34 tag sources, pinned dependency h1 inputs and official Go 1.26.11.
# It is NOT the upstream release EXE (whose build metadata included "dirty").
# Source/build provenance is bound in assets/native/mihomo/selfbuild-lock.json.
from .legacy_names import MIHOMO_CORE_VERSION

CORE_VERSION = MIHOMO_CORE_VERSION
CORE_SHA256 = "8a8f434f4f37d75d871645f51e62eca042e4fd76da470cc81f4c4705eac44905"
DRAIN_SECONDS = 15.0
START_SECONDS = 5.0


class ProxyCoreError(RuntimeError):
    pass


class ProxyBusyError(ProxyCoreError):
    pass


class _StrictJob:
    """Unlike download workers: KILL_ON_JOB_CLOSE and *no* breakaway flags."""
    def __init__(self):
        if os.name != "nt":
            raise ProxyCoreError("受控代理内核目前仅支持 Windows")
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
        kernel.CreateJobObjectW.restype = wt.HANDLE
        kernel.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
        kernel.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
        kernel.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
        kernel.QueryInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)]
        kernel.QueryInformationJobObject.restype = wt.BOOL
        kernel.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        kernel.OpenProcess.restype = wt.HANDLE
        kernel.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
        kernel.WaitForSingleObject.restype = wt.DWORD
        kernel.CloseHandle.argtypes = [wt.HANDLE]

        class Basic(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                        ("flags", wt.DWORD), ("min", ctypes.c_size_t), ("max", ctypes.c_size_t),
                        ("active", wt.DWORD), ("affinity", ctypes.c_size_t),
                        ("priority", wt.DWORD), ("scheduling", wt.DWORD)]

        class IO(ctypes.Structure):
            _fields_ = [("v" + str(i), ctypes.c_uint64) for i in range(6)]

        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", IO), ("process_memory", ctypes.c_size_t),
                        ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t),
                        ("peak_job", ctypes.c_size_t)]

        self.kernel, self.handle = kernel, kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ProxyCoreError("无法创建代理进程 Job；未启动内核")
        info = Extended()
        info.basic.flags = 0x2000
        if not kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            self.close()
            raise ProxyCoreError("无法限制代理 Job；未启动内核")

    def assign(self, process):
        if not self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise ProxyCoreError("代理进程无法加入受限 Job；已拒绝运行")

    def resume(self, process):
        # Popen closes the primary thread handle. Resume using the ORIGINAL process
        # handle, never reopen a PID (which could have been recycled).
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        ntdll.NtResumeProcess.argtypes = [wt.HANDLE]
        ntdll.NtResumeProcess.restype = ctypes.c_long
        if ntdll.NtResumeProcess(int(process._handle)) != 0:
            raise ProxyCoreError("无法恢复受控代理进程")

    def kill_original(self, process):
        self.kernel.TerminateProcess(int(process._handle), 1)

    def terminate(self):
        if self.handle:
            self.kernel.TerminateJobObject(self.handle, 1)

    def open_member_sync_handles(self) -> list:
        if not self.handle:
            return []
        class PidList(ctypes.Structure):
            _fields_ = [("assigned", wt.DWORD), ("count", wt.DWORD), ("pids", ctypes.c_size_t * 64)]
        pl = PidList()
        returned = wt.DWORD()
        if not self.kernel.QueryInformationJobObject(self.handle, 3, ctypes.byref(pl), ctypes.sizeof(pl), ctypes.byref(returned)):
            return []
        handles = []
        for i in range(min(int(pl.count), 64)):
            pid = int(pl.pids[i])
            if pid > 0:
                h = self.kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE only
                if h:
                    handles.append(h)
        return handles

    def wait_sync_handles(self, handles: list, timeout_ms: int = 3000) -> None:
        for h in handles:
            if h:
                self.kernel.WaitForSingleObject(h, timeout_ms)

    def close_sync_handles(self, handles: list) -> None:
        for h in handles:
            if h:
                self.kernel.CloseHandle(h)

    def wait_empty(self, timeout=2.0):
        if not self.handle:
            return
        class Accounting(ctypes.Structure):
            _fields_ = [("user_time", ctypes.c_int64), ("kernel_time", ctypes.c_int64),
                        ("period_user_time", ctypes.c_int64), ("period_kernel_time", ctypes.c_int64),
                        ("page_faults", wt.DWORD), ("total_processes", wt.DWORD),
                        ("active_processes", wt.DWORD), ("terminated_processes", wt.DWORD)]
        acct = Accounting()
        returned = wt.DWORD()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.kernel.QueryInformationJobObject(self.handle, 1, ctypes.byref(acct), ctypes.sizeof(acct), ctypes.byref(returned)):
                return
            if acct.active_processes == 0:
                return
            time.sleep(0.01)

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


class _OwnedProcess:
    def __init__(self, process, job):
        self.process, self.job = process, job
        self.closed = False

    @classmethod
    def launch(cls, executable, directory, config, on_created=None, *, check=False):
        job = _StrictJob()
        process = None
        owner = None
        try:
            # No shell, no BREAKAWAY, no inherited application/environment proxy.
            environment = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
            environment.update({"TEMP": str(directory), "TMP": str(directory), "HOME": str(directory),
                                "USERPROFILE": str(directory), "APPDATA": str(directory), "LOCALAPPDATA": str(directory)})
            args = [str(executable)] + (["-t"] if check else []) + ["-d", str(directory), "-f", str(config)]
            process = subprocess.Popen(args,
                                       cwd=str(directory), env=environment, shell=False, close_fds=True,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       creationflags=0x00000004 | 0x08000000)
            owner = cls(process, job)
            if on_created is not None:
                on_created(owner)  # retain the original handles before assignment/resume
            job.assign(process)
            job.resume(process)
            return owner
        except BaseException:
            if process is not None:
                owner = owner or cls(process, job)
                owner.close()  # terminate original handle even if assignment failed
            else:
                job.close()
            raise ProxyCoreError("代理启动失败，已清理本次自有进程") from None

    def poll(self):
        return self.process.poll()

    def close(self):
        if self.closed:
            return
        # Terminate through original handles. Wait/reap BEFORE releasing the handles.
        sync_handles = self.job.open_member_sync_handles()
        try:
            self.job.terminate()
            if self.process.poll() is None:
                self.job.kill_original(self.process)
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.job.kill_original(self.process)
                self.process.wait(timeout=3)
            if self.process.poll() is None:
                raise ProxyCoreError("代理进程退出尚未确认；不能释放所有权")
            self.job.wait_sync_handles(sync_handles, 3000)
            self.job.wait_empty(timeout=2.0)
        finally:
            self.job.close_sync_handles(sync_handles)
        self.job.close()
        handle = getattr(self.process, "_handle", None)
        if handle is not None:
            handle.Close()
        self.closed = True


def _listener_owned(port, pid):
    if os.name != "nt":
        return False
    iphlp = ctypes.WinDLL("iphlpapi", use_last_error=True)
    iphlp.GetExtendedTcpTable.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.DWORD), wt.BOOL,
                                        wt.ULONG, ctypes.c_int, wt.ULONG]
    size = wt.DWORD()
    iphlp.GetExtendedTcpTable(None, ctypes.byref(size), False, socket.AF_INET, 3, 0)
    if not 4 <= size.value <= 4 * 1024 * 1024:
        return False
    buffer = ctypes.create_string_buffer(size.value)
    if iphlp.GetExtendedTcpTable(buffer, ctypes.byref(size), False, socket.AF_INET, 3, 0):
        return False
    rows = ctypes.cast(buffer, ctypes.POINTER(wt.DWORD))
    for i in range(rows[0]):
        offset = 1 + 6 * i
        if offset + 5 >= size.value // 4:
            return False
        if (rows[offset] == 2 and socket.ntohs(rows[offset + 2] & 0xffff) == port
                and rows[offset + 5] == pid and rows[offset + 1] == int.from_bytes(socket.inet_aton("127.0.0.1"), "little")):
            return True
    return False


def minimal_config(node: ProxyNode, port: int, username: str, password: str) -> dict:
    node = validate_node(node.record())
    return {"mixed-port": port, "bind-address": "127.0.0.1", "allow-lan": False,
            "authentication": [username + ":" + password], "skip-auth-prefixes": [],
            "mode": "rule", "log-level": "silent", "ipv6": False,
            "external-controller": "", "external-ui": "", "find-process-mode": "off",
            "tun": {"enable": False}, "dns": {"enable": False},
            "profile": {"store-selected": False, "store-fake-ip": False},
            "geo-auto-update": False, "proxies": [node.core_proxy()],
            "rules": ["MATCH,og-selected"]}


@dataclass
class _Epoch:
    number: int
    node: ProxyNode = field(repr=False)
    endpoint: str = field(repr=False)
    owner: object = field(repr=False)
    directory: Path
    leases: int = 0
    retired_at: float | None = None


class ProxyLease:
    """Hold across the *physical* search call; cancellation of its UI is not release."""
    def __init__(self, manager, epoch):
        self._manager, self._epoch = manager, epoch
        self.endpoint, self.epoch = epoch.endpoint, epoch.number
        self._released = False

    def __repr__(self):
        return f"ProxyLease(epoch={self.epoch}, released={self._released})"

    def release(self):
        with self._manager._lock:
            if not self._released:
                self._released = True
                self._epoch.leases -= 1
                self._manager._reap_locked()
                self._manager._condition.notify_all()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.release()


class ProxyManager:
    def __init__(self, parent=None, core_path=None, work_dir=None):
        self.parent = parent
        self.core_path = Path(core_path) if core_path else None
        self.work_dir = Path(work_dir) if work_dir else None
        self.store = ProxyStore(self.work_dir / "subscriptions.dpapi" if self.work_dir else None)
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._current = None
        self._preparing = None
        self._retired = []
        self._counter = 0
        self._closed = False
        self._monitor = None
        self._wake = threading.Event()
        self.state = "stopped"
        self.last_error = ""
        self.selected = None

    @property
    def endpoint(self) -> str | None:
        # A display/readiness query never performs process cleanup. Dispatch must
        # use acquire(), whose serialized check is authoritative.
        if not self._lock.acquire(blocking=False):
            return None
        try:
            current = self._current
            if current is not None and current.owner.poll() is not None:
                self.state, self.last_error = "failed", "代理内核意外退出；搜索代理已停止"
                return None
            return current.endpoint if current is not None and self.state == "running" else None
        finally:
            self._lock.release()

    @property
    def status(self) -> dict:
        # A GUI status timer must not block on a 5-second startup or process reap.
        # The unlocked branch is a best-effort display snapshot, never an authority
        # for dispatch: acquire() remains strictly serialized under the owner lock.
        locked = self._lock.acquire(blocking=False)
        try:
            current = self._current
            retired = tuple(self._retired)
            state, error = self.state, self.last_error
            if locked and current is not None and current.owner.poll() is not None:
                state, error = "failed", "代理内核意外退出；搜索代理已停止"
                self.state, self.last_error = state, error
            return {"state": state, "error": error,
                    "epoch": current.number if current else None,
                    "active_leases": sum(e.leases for e in retired) + (current.leases if current else 0),
                    "core_count": len(retired) + bool(current),
                    "selected_id": self.selected.id if self.selected else "",
                    "selected_name": self.selected.name if self.selected else ""}
        finally:
            if locked:
                self._lock.release()

    def acquire(self) -> ProxyLease:
        with self._lock:
            self._reap_locked()
            if self._closed or self._current is None:
                raise ProxyCoreError("搜索代理未运行；不会静默改为直连")
            self._current.leases += 1
            return ProxyLease(self, self._current)

    def _resolve_core(self):
        if self.core_path:
            return self.core_path.absolute()
        root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
        return root / "assets" / "native" / "mihomo" / "mihomo-windows-amd64-compatible.exe"

    def _spawn_epoch(self, node):
        if os.name != "nt":
            raise ProxyCoreError("受控代理内核目前仅支持 Windows")
        source = self._resolve_core()
        try:
            if source.is_symlink() or getattr(source.lstat(), "st_file_attributes", 0) & 0x400:
                raise ValueError
            with source.open("rb") as stream:
                data = stream.read(100 * 1024 * 1024 + 1)
            if len(data) > 100 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != CORE_SHA256:
                raise ValueError
        except (OSError, ValueError):
            raise ProxyCoreError(f"Mihomo {CORE_VERSION} 缺失或 SHA256 不匹配，已拒绝运行") from None
        parent = private_directory(self.work_dir) if self.work_dir else Path(tempfile.gettempdir())
        directory = Path(tempfile.mkdtemp(prefix="cozone-proxy-", dir=parent))
        owner = None
        try:
            private_directory(directory)
            executable = directory / "mihomo.exe"
            private_write(executable, data)
            if hashlib.sha256(executable.read_bytes()).hexdigest() != CORE_SHA256:
                raise ProxyCoreError("内核临时副本校验失败")
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            username, password = secrets.token_hex(12), secrets.token_hex(24)
            config = directory / "config.json"
            private_write(config, json.dumps(minimal_config(node, port, username, password)).encode())
            epoch = _Epoch(self._counter + 1, node,
                           f"http://{username}:{password}@127.0.0.1:{port}", None, directory)
            self._preparing = epoch
            def retain(created):
                epoch.owner = created
            owner = _OwnedProcess.launch(executable, directory, config, on_created=retain)
            deadline = time.monotonic() + START_SECONDS
            while time.monotonic() < deadline:
                if owner.poll() is not None:
                    raise ProxyCoreError("代理内核启动后退出；旧节点未更改")
                if _listener_owned(port, owner.process.pid):
                    self._preparing = None
                    return epoch
                time.sleep(0.05)
            raise ProxyCoreError("代理监听未就绪或端口不属于自有内核")
        except BaseException:
            pending, self._preparing = self._preparing, None
            if pending is not None and pending.owner is not None:
                pending.retired_at = time.monotonic()
                self._retired.append(pending)
                # Keep it in _retired if close/reap/cleanup fails. No replacement
                # may launch until that original ownership is settled.
                self._dispose(pending)
                self._retired.remove(pending)
            else:
                shutil.rmtree(directory)
            raise

    def _reap_locked(self):
        now = time.monotonic()
        for epoch in tuple(self._retired):
            if not epoch.leases or now - epoch.retired_at >= DRAIN_SECONDS or epoch.owner.poll() is not None:
                self._dispose(epoch)
                self._retired.remove(epoch)
        if self._current and self._current.owner.poll() is not None:
            # Invalidate readiness before a possibly slow or failed native reap.
            # The original epoch remains owned until close() really completes.
            self.state, self.last_error = "failed", "代理内核意外退出；搜索代理已停止"
            epoch = self._current
            self._dispose(epoch)
            self._current = None
        if not self._current and not self._retired and self.state == "draining":
            self.state = "stopped"

    def _dispose(self, epoch):
        try:
            epoch.owner.close()
            for attempt in range(20):
                if not epoch.directory.exists():
                    break
                try:
                    shutil.rmtree(epoch.directory)
                    break
                except PermissionError:
                    if attempt == 19:
                        raise
                    time.sleep(0.02)
        except Exception:
            self.last_error = "代理退出或凭据临时目录清理失败；保留所有权供再次收尾"
            raise ProxyCoreError(self.last_error) from None

    def _ensure_monitor(self):
        if self._monitor is not None:
            return
        def monitor():
            while not self._wake.wait(0.1):
                try:
                    with self._lock:
                        self._reap_locked()
                except Exception:
                    # Retain ownership; status reports cleanup failure, not raw core output.
                    pass
        self._monitor = threading.Thread(target=monitor, name="og-proxy-owner", daemon=True)
        self._monitor.start()

    def start(self, node: ProxyNode):
        return self.select(node)

    def select(self, node: ProxyNode):
        if not isinstance(node, ProxyNode):
            raise ProxyCoreError("请先选择已验证的订阅节点")
        node = validate_node(node.record())
        with self._lock:
            if self._closed:
                raise ProxyCoreError("代理管理器已经关闭")
            self._reap_locked()
            if self._current and self._current.node.id == node.id:
                return self._current.endpoint
            if self._retired:
                raise ProxyBusyError("旧搜索仍在收尾，请等待最多 15 秒后再切换；当前节点未更改")
            previous_state = self.state
            self.state = "starting"
            new = None
            try:
                new = self._spawn_epoch(node)
                if any(n.id == node.id for n in self.store.nodes()):
                    self.store.select(node.id)
            except BaseException as error:
                if new is not None:
                    new.retired_at = time.monotonic()
                    self._retired.append(new)
                    try:
                        self._dispose(new)
                        self._retired.remove(new)
                    except ProxyCoreError:
                        pass  # retained original handles and directory for retry
                self.state = previous_state if self._current else "failed"
                self.last_error = ((str(error) + "；") if isinstance(error, (ProxyCoreError, ProxyStoreError)) else "") + "代理节点启动或保存失败；保留原节点及选择"
                if self._retired:
                    self._ensure_monitor()
                raise ProxyCoreError(self.last_error) from None
            old = self._current
            self._current, self.selected = new, node
            self._counter = new.number
            self.state, self.last_error = "running", ""
            if old:
                old.retired_at = time.monotonic()
                self._retired.append(old)
            self._ensure_monitor()
            self._reap_locked()
            if self._current is not new:
                raise ProxyCoreError(self.last_error or "代理内核启动后退出；搜索代理未就绪")
            return new.endpoint

    def stop(self):
        with self._lock:
            if self._current:
                self._current.retired_at = time.monotonic()
                self._retired.append(self._current)
                self._current = None
            self.state = "draining" if self._retired else "stopped"
            self._reap_locked()

    def shutdown(self):
        with self._lock:
            self._closed = True
            self.stop()
            deadline = time.monotonic() + DRAIN_SECONDS
            while self._retired and time.monotonic() < deadline:
                self._condition.wait(min(0.1, max(0, deadline - time.monotonic())))
                self._reap_locked()
            for epoch in tuple(self._retired):
                self._dispose(epoch)
                self._retired.remove(epoch)
            self.state = "stopped"
            self._wake.set()
        if self._monitor and self._monitor is not threading.current_thread():
            self._monitor.join(timeout=1)
        self.store.close()

    def preview_url(self, url, *, name="我的订阅", fetcher=None, stop=None, route="proxy"):
        return self._fetch_preview(validate_url(url), name, None, fetcher, stop, route=route)

    def preview_refresh(self, subscription_id, *, fetcher=None, stop=None, route="proxy"):
        name, url = self.store.refresh_source(subscription_id)
        return self._fetch_preview(url, name, subscription_id, fetcher, stop, route=route)

    def _fetch_preview(self, url, name, subscription_id, fetcher, stop, *, route="proxy"):
        """Explicit anonymous bounded fetch, never automatic and never via the subscription author API."""
        validate_url(url)
        if route not in ("proxy", "direct"):
            raise ProxyCoreError("请明确选择通过搜索代理或匿名直连读取订阅")
        if fetcher is None:
            from .resource_transport import fetch
            fetcher = fetch
        lease = None
        try:
            if route == "proxy":
                lease = self.acquire()
            response = fetcher(url, stop=stop, deadline=time.monotonic() + 25,
                               proxy_url=lease.endpoint if lease else None)
            if stop is not None and stop.is_set():
                raise ProxyCoreError("已取消订阅刷新，未保存")
            return self.store.preview(response.body, name=name, url=url, subscription_id=subscription_id)
        except (ProxyCoreError, ProxySubscriptionError, ProxyStoreError):
            raise
        except Exception:
            raise ProxyCoreError("订阅刷新失败或已取消；旧节点保持不变") from None
        finally:
            if lease:
                lease.release()
