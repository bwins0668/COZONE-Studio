"""Fakecore ownership and pinned OmniGrab self-built Mihomo verification.

OG_PROXY_OFFICIAL_CORE remains the compatible opt-in path variable only. The
artifact selected by it must match the self-built CORE_SHA256, not upstream EXE.
"""
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from cozone.core import proxy_core as core
from cozone.core.proxy_subscriptions import validate_node
from test_v026_proxy_secrets import MemorySecrets
from cozone.core.proxy_store import ProxyStore


def node(name="synthetic"):
    return validate_node({"name": name, "type": "http", "server": "127.0.0.1", "port": 9})


class FakeOwner:
    def __init__(self):
        self.closed = False
        self.dead = False
    def poll(self):
        return 0 if self.dead else None
    def close(self):
        self.closed = True
        self.dead = True


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="og-proxy-epochs-")
        self.manager = core.ProxyManager(work_dir=self.temp.name)
        self.manager.store = ProxyStore(Path(self.temp.name) / "store.dpapi", secrets_backend=MemorySecrets())
        self.epochs = []
        def spawn(selected):
            directory = Path(tempfile.mkdtemp(dir=self.temp.name))
            epoch = core._Epoch(self.manager._counter + 1, selected,
                                "http://synthetic-user:synthetic-password@127.0.0.1:12345", FakeOwner(), directory)
            self.epochs.append(epoch)
            return epoch
        self.manager._spawn_epoch = spawn
    def tearDown(self):
        for epoch in self.epochs:
            epoch.leases = 0
        self.manager.shutdown()
        self.temp.cleanup()

    def test_default_stopped_and_no_fallback(self):
        self.assertIsNone(self.manager.endpoint)
        with self.assertRaises(core.ProxyCoreError):
            self.manager.acquire()

    def test_switch_drains_old_physical_lease_and_bounds_two(self):
        self.manager.start(node())
        lease = self.manager.acquire()
        old = self.epochs[0]
        self.assertNotIn("synthetic-password", repr(lease))
        self.manager.select(node("second"))
        self.assertFalse(old.owner.closed)
        self.assertEqual(self.manager.status["core_count"], 2)
        with self.assertRaises(core.ProxyBusyError):
            self.manager.select(node("third"))
        self.assertEqual(len(self.epochs), 2)
        lease.release()
        lease.release()
        self.assertTrue(old.owner.closed)
        self.assertFalse(old.directory.exists())
        self.manager.select(node("third"))
        self.assertEqual(self.manager.status["core_count"], 1)

    def test_stop_disables_new_leases_but_not_inflight(self):
        self.manager.start(node())
        lease = self.manager.acquire()
        self.manager.stop()
        self.assertIsNone(self.manager.endpoint)
        self.assertFalse(self.epochs[0].owner.closed)
        self.assertEqual(self.manager.state, "draining")
        with self.assertRaises(core.ProxyCoreError):
            self.manager.acquire()
        lease.release()
        self.assertTrue(self.epochs[0].owner.closed)
        self.assertEqual(self.manager.state, "stopped")

    def test_drain_deadline_is_bounded(self):
        self.manager.start(node())
        lease = self.manager.acquire()
        self.manager.stop()
        with patch.object(core, "DRAIN_SECONDS", 0):
            deadline = time.monotonic() + 2
            while self.manager.status["core_count"] and time.monotonic() < deadline:
                time.sleep(.005)
            self.assertEqual(self.manager.status["core_count"], 0)
        self.assertTrue(self.epochs[0].owner.closed)
        lease.release()

    def test_failure_rolls_back_running_epoch_and_selection(self):
        self.manager.start(node())
        endpoint = self.manager.endpoint
        with patch.object(self.manager, "_spawn_epoch", side_effect=RuntimeError("secret-token")):
            with self.assertRaises(core.ProxyCoreError) as context:
                self.manager.select(node("other"))
        self.assertEqual(self.manager.endpoint, endpoint)
        self.assertEqual(self.manager.selected.id, node().id)
        self.assertFalse(self.epochs[0].owner.closed)
        self.assertNotIn("secret-token", str(context.exception))

    def test_store_commit_failure_closes_new_and_retains_old(self):
        self.manager.store.confirm(self.manager.store.preview(json.dumps({"proxies": [node("saved").record()]})))
        self.manager.start(node())
        with patch.object(self.manager.store, "select", side_effect=core.ProxyStoreError("no-save")):
            with self.assertRaises(core.ProxyCoreError):
                self.manager.select(node("saved"))
        self.assertTrue(self.epochs[-1].owner.closed)
        self.assertFalse(self.epochs[0].owner.closed)
        self.assertEqual(self.manager.selected.id, node().id)

    def test_crash_invalidates_endpoint_without_restart(self):
        self.manager.start(node())
        self.epochs[0].owner.dead = True
        self.assertIsNone(self.manager.endpoint)
        self.assertEqual(self.manager.state, "failed")
        self.assertEqual(len(self.epochs), 1)

    def test_explicit_refresh_is_preview_only_and_releases_lease(self):
        self.manager.store.confirm(self.manager.store.preview(json.dumps({"proxies": [node().record()]}),
                                                             url="https://example.invalid/sub?synthetic=secret"))
        ident = self.manager.store.subscriptions()[0]["id"]
        self.manager.start(node())
        before = self.manager.store.path.read_bytes()
        calls = []
        def fetch(url, **kwargs):
            calls.append(kwargs)
            self.assertEqual(self.manager.status["active_leases"], 1)
            return type("Response", (), {"body": json.dumps({"proxies": [node("new").record()]}).encode()})()
        preview = self.manager.preview_refresh(ident, fetcher=fetch)
        self.assertEqual(before, self.manager.store.path.read_bytes())
        self.assertEqual(preview.nodes[0].name, "new")
        self.assertEqual(self.manager.status["active_leases"], 0)
        self.assertIn("127.0.0.1", calls[0]["proxy_url"])
        self.assertNotIn("secret", repr(preview))

    def test_mismatched_executable_fails_before_popen(self):
        source = Path(self.temp.name) / "not-selfbuilt.exe"
        source.write_bytes(b"synthetic-not-an-executable")
        with patch.object(self.manager, "_resolve_core", return_value=source), patch.object(core._OwnedProcess, "launch") as launch:
            with self.assertRaises(core.ProxyCoreError):
                core.ProxyManager._spawn_epoch(self.manager, node())
            launch.assert_not_called()
        self.assertEqual(list(Path(self.temp.name).glob("cozone-proxy-*")), [])

    def test_cleanup_failure_retains_original_epoch_until_retry(self):
        self.manager.start(node())
        epoch = self.epochs[0]
        epoch.owner.dead = True
        with patch.object(epoch.owner, "close", side_effect=OSError("synthetic cleanup")):
            with self.assertRaises(core.ProxyCoreError):
                self.manager.acquire()
            self.assertIs(self.manager._current, epoch)
        self.assertIsNone(self.manager.endpoint)
        deadline = time.monotonic() + 2
        while not epoch.owner.closed and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertTrue(epoch.owner.closed)

    def test_status_never_performs_a_slow_reap_on_the_query_thread(self):
        self.manager.start(node())
        # Isolate the query: a display read must not itself take over cleanup.
        self.manager._wake.set()
        self.manager._monitor.join(timeout=2)
        self.assertFalse(self.manager._monitor.is_alive())
        epoch = self.epochs[0]
        epoch.owner.dead = True
        with patch.object(epoch.owner, "close", side_effect=lambda: time.sleep(.5)) as close:
            before = time.monotonic()
            status = self.manager.status
            elapsed = time.monotonic() - before
            self.assertLess(elapsed, .2)
            close.assert_not_called()
            self.assertEqual(status["state"], "failed")
            self.assertEqual(status["core_count"], 1)  # ownership is not discarded
            self.assertIsNone(self.manager.endpoint)
            close.assert_not_called()
        self.assertIs(self.manager._current, epoch)

    def test_status_remains_responsive_while_owner_monitor_reaps(self):
        self.manager.start(node())
        epoch = self.epochs[0]
        entered, release = threading.Event(), threading.Event()
        original_close = epoch.owner.close
        def blocked_close():
            entered.set()
            self.assertTrue(release.wait(2))
            original_close()
        epoch.owner.close = blocked_close
        epoch.owner.dead = True
        try:
            self.assertTrue(entered.wait(2))
            before = time.monotonic()
            # Monitor owns the native handles during close; the busy-lock query
            # must use only its cached state, never poll those handles itself.
            with patch.object(epoch.owner, "poll", side_effect=AssertionError("query polled during close")):
                status = self.manager.status
            self.assertIsNone(self.manager.endpoint)
            self.assertLess(time.monotonic() - before, .2)
            self.assertEqual(status["state"], "failed")
            self.assertEqual(status["core_count"], 1)
            self.assertFalse(epoch.owner.closed)
        finally:
            release.set()
        deadline = time.monotonic() + 2
        while not epoch.owner.closed and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertTrue(epoch.owner.closed)

    def test_start_never_returns_an_endpoint_for_an_already_reaped_core(self):
        spawn = self.manager._spawn_epoch
        def died_before_commit(selected):
            epoch = spawn(selected)
            epoch.owner.dead = True
            return epoch
        self.manager._spawn_epoch = died_before_commit
        with self.assertRaises(core.ProxyCoreError):
            self.manager.start(node())
        self.assertEqual(self.manager.state, "failed")
        self.assertIsNone(self.manager.endpoint)
        self.assertIsNone(self.manager._current)
        self.assertTrue(self.epochs[0].owner.closed)
        self.assertFalse(self.epochs[0].directory.exists())

    def test_monitor_retries_original_epoch_if_first_post_start_cleanup_fails(self):
        spawn = self.manager._spawn_epoch
        attempts = []
        release = threading.Event()
        def died_before_commit(selected):
            epoch = spawn(selected)
            epoch.owner.dead = True
            original_close = epoch.owner.close
            def close():
                attempts.append(threading.get_ident())
                if len(attempts) == 1:
                    raise OSError("synthetic first cleanup failure")
                self.assertTrue(release.wait(2))
                original_close()
            epoch.owner.close = close
            return epoch
        self.manager._spawn_epoch = died_before_commit
        try:
            with self.assertRaises(core.ProxyCoreError):
                self.manager.start(node())
            epoch = self.epochs[0]
            self.assertIs(self.manager._current, epoch)
            self.assertIsNone(self.manager.endpoint)
            self.assertIsNotNone(self.manager._monitor)
        finally:
            release.set()
        deadline = time.monotonic() + 2
        while (not epoch.owner.closed or epoch.directory.exists()) and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertTrue(epoch.owner.closed)
        self.assertFalse(epoch.directory.exists())
        self.assertEqual(len(self.epochs), 1)
        self.assertGreaterEqual(len(attempts), 2)
        self.assertNotEqual(attempts[-1], threading.get_ident())

    def test_failed_proxy_intent_never_falls_back_to_direct_subscription_fetch(self):
        self.manager.start(node())
        self.epochs[0].owner.dead = True
        calls = []
        def fetch(url, **kwargs):
            calls.append(kwargs)
            return type("Response", (), {"body": json.dumps({"proxies": [node().record()]}).encode()})()
        with self.assertRaises(core.ProxyCoreError):
            self.manager.preview_url("https://example.invalid/sub", fetcher=fetch)
        self.assertEqual(calls, [])
        self.assertEqual(self.manager.state, "failed")

    def test_bootstrap_and_post_failure_direct_fetch_require_an_explicit_route(self):
        calls = []
        def fetch(url, **kwargs):
            calls.append(kwargs)
            return type("Response", (), {"body": json.dumps({"proxies": [node().record()]}).encode()})()
        url = "https://example.invalid/sub"
        with self.assertRaises(core.ProxyCoreError):
            self.manager.preview_url(url, fetcher=fetch)
        self.assertEqual(calls, [])
        self.assertEqual(len(self.manager.preview_url(url, fetcher=fetch, route="direct").nodes), 1)
        self.assertIsNone(calls[-1]["proxy_url"])
        with patch.object(self.manager, "_spawn_epoch", side_effect=RuntimeError("synthetic startup failure")):
            with self.assertRaises(core.ProxyCoreError):
                self.manager.start(node())
        for route in ("proxy", "invalid", None):
            with self.assertRaises(core.ProxyCoreError):
                self.manager.preview_url(url, fetcher=fetch, route=route)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.manager.preview_url(url, fetcher=fetch, route="direct").nodes), 1)
        self.assertIsNone(calls[-1]["proxy_url"])

    def test_draining_proxy_subscription_fetch_does_not_direct_or_release_its_lease(self):
        self.manager.start(node())
        lease = self.manager.acquire()
        self.manager.stop()
        calls = []
        def fetch(url, **kwargs):
            calls.append(kwargs)
            return type("Response", (), {"body": json.dumps({"proxies": [node().record()]}).encode()})()
        try:
            with self.assertRaises(core.ProxyCoreError):
                self.manager.preview_url("https://example.invalid/sub", fetcher=fetch)
            self.assertEqual(calls, [])
            self.assertEqual(self.manager.status["active_leases"], 1)
            self.assertFalse(self.epochs[0].owner.closed)
        finally:
            lease.release()

    def test_status_timer_never_waits_for_startup_owner_lock(self):
        acquired, release = threading.Event(), threading.Event()
        def hold():
            with self.manager._lock:
                self.manager.state = "starting"
                acquired.set()
                release.wait(2)
        thread = threading.Thread(target=hold)
        thread.start()
        acquired.wait(2)
        before = time.monotonic()
        status = self.manager.status
        elapsed = time.monotonic() - before
        release.set()
        thread.join(2)
        self.assertLess(elapsed, 0.2)
        self.assertEqual(status["state"], "starting")

    def test_config_has_only_generated_surfaces(self):
        value = core.minimal_config(node(), 12345, "u", "p")
        self.assertEqual(value["bind-address"], "127.0.0.1")
        self.assertFalse(value["allow-lan"])
        self.assertFalse(value["tun"]["enable"])
        self.assertEqual(value["external-controller"], "")
        self.assertEqual(value["authentication"], ["u:p"])
        self.assertEqual(value["rules"], ["MATCH,og-selected"])
        for key in ("proxy-providers", "rule-providers", "script", "listeners", "external-ui-url"):
            self.assertNotIn(key, value)


@unittest.skipUnless(os.name == "nt", "strict Windows Job ownership")
class OwnedProcessTests(unittest.TestCase):
    def exercise(self, failure=None):
        real_popen = subprocess.Popen
        processes = []
        calls = []
        with tempfile.TemporaryDirectory(prefix="og-proxy-job-") as directory:
            marker = Path(directory) / "resumed.txt"
            code = "from pathlib import Path; import sys,time; Path(sys.argv[1]).write_text('resumed'); time.sleep(60)"
            def popen(args, **kwargs):
                self.assertTrue(kwargs["creationflags"] & 4)
                self.assertFalse(kwargs["creationflags"] & 0x01000000)
                process = real_popen([sys.executable, "-I", "-c", code, str(marker)], **kwargs)
                processes.append(process)
                calls.append("suspended")
                time.sleep(0.1)
                self.assertFalse(marker.exists())
                return process
            original_assign = core._StrictJob.assign
            original_resume = core._StrictJob.resume
            def assign(job, process):
                calls.append("assign")
                if failure == "assign":
                    raise OSError("synthetic")
                original_assign(job, process)
                self.assertFalse(marker.exists())
            def resume(job, process):
                calls.append("resume")
                if failure == "resume":
                    raise OSError("synthetic")
                original_resume(job, process)
            with patch.object(core.subprocess, "Popen", side_effect=popen), patch.object(core._StrictJob, "assign", assign), patch.object(core._StrictJob, "resume", resume):
                if failure:
                    with self.assertRaises(core.ProxyCoreError):
                        core._OwnedProcess.launch(Path(directory) / "ignored.exe", Path(directory), Path(directory) / "config.json")
                else:
                    owner = core._OwnedProcess.launch(Path(directory) / "ignored.exe", Path(directory), Path(directory) / "config.json")
                    try:
                        import ctypes
                        from ctypes import wintypes as wt
                        owner.job.kernel.QueryInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                                              wt.DWORD, ctypes.POINTER(wt.DWORD)]
                        info, returned = ctypes.create_string_buffer(144), wt.DWORD()
                        self.assertTrue(owner.job.kernel.QueryInformationJobObject(owner.job.handle, 9, info, 144, ctypes.byref(returned)))
                        flags = wt.DWORD.from_buffer(info, 16).value
                        self.assertTrue(flags & 0x2000)
                        self.assertFalse(flags & (0x0800 | 0x1000))
                        deadline = time.monotonic() + 3
                        while not marker.exists() and time.monotonic() < deadline:
                            time.sleep(0.01)
                        self.assertTrue(marker.exists())
                    finally:
                        owner.close()
                    owner.close()
                    self.assertTrue(owner.closed)
            for process in processes:
                self.assertIsNotNone(process.returncode)
                self.assertIsNotNone(process.poll())
                self.assertTrue(process._handle.closed)
            self.assertEqual(calls[:2], ["suspended", "assign"])
            if failure != "assign":
                self.assertEqual(calls[2], "resume")
    def test_owned_suspend_job_resume_reap(self):
        self.exercise()
    def test_assign_failure_terminates_original_handle(self):
        self.exercise("assign")
    def test_resume_failure_terminates_original_handle(self):
        self.exercise("resume")


@unittest.skipUnless(os.environ.get("OG_PROXY_OFFICIAL_CORE"), "set exact SHA-verified selfbuilt path explicitly")
class SelfbuiltCoreTests(unittest.TestCase):
    def test_selfbuilt_native_config_check_modern_node_shapes(self):
        from test_v026_proxy_subscriptions import modern_nodes
        from cozone.core.proxy_secrets import private_write, private_directory
        source = Path(os.environ["OG_PROXY_OFFICIAL_CORE"])
        payload = source.read_bytes()
        self.assertEqual(hashlib.sha256(payload).hexdigest(), core.CORE_SHA256)
        with tempfile.TemporaryDirectory(prefix="og-selfbuilt-config-check-") as temporary:
            directory = private_directory(Path(temporary))
            executable = directory / "verified-mihomo.exe"
            private_write(executable, payload)
            self.assertEqual(hashlib.sha256(executable.read_bytes()).hexdigest(), core.CORE_SHA256)
            for raw_node in modern_nodes():
                selected = validate_node(raw_node)
                with self.subTest(protocol=selected.protocol, name=selected.name):
                    config = directory / "config.json"
                    private_write(config, json.dumps(core.minimal_config(selected, 12345, "synthetic", "test-only")).encode())
                    owner = core._OwnedProcess.launch(executable, directory, config, check=True)
                    try:
                        self.assertEqual(owner.process.wait(timeout=5), 0, "native -t rejected the typed node shape")
                    finally:
                        owner.close()
                    self.assertTrue(owner.closed)
                    config.unlink()

    def test_selfbuilt_start_auth_loopback_request_stop(self):
        source = Path(os.environ["OG_PROXY_OFFICIAL_CORE"])
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), core.CORE_SHA256)
        # The sole upstream is our own TCP listener. It returns a synthetic HTTP
        # response without forwarding or resolving any target, ever.
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(2)
        listener.settimeout(5)
        contacts = []
        def upstream():
            try:
                conn, _ = listener.accept()
                with conn:
                    request = conn.recv(8192)
                    contacts.append(request)
                    if request.startswith(b"CONNECT "):
                        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                        request = conn.recv(8192)
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\nConnection: close\r\n\r\nfixture")
            except OSError:
                pass
        thread = threading.Thread(target=upstream, daemon=True)
        thread.start()
        with tempfile.TemporaryDirectory(prefix="og-selfbuilt-proxy-") as directory:
            manager = core.ProxyManager(core_path=source, work_dir=directory)
            proxy_node = validate_node({"name": "synthetic-loopback-only", "type": "http", "server": "127.0.0.1", "port": listener.getsockname()[1]})
            try:
                endpoint = manager.start(proxy_node)
                self.assertEqual(contacts, [])  # startup has no implicit node test
                from urllib.parse import urlsplit
                import base64
                parts = urlsplit(endpoint)
                with socket.create_connection(("127.0.0.1", parts.port), timeout=3) as unauthorized:
                    unauthorized.sendall(b"GET http://127.0.0.1:9/fixture HTTP/1.1\r\nHost: 127.0.0.1:9\r\nConnection: close\r\n\r\n")
                    self.assertIn(b"407", unauthorized.recv(4096))
                self.assertEqual(contacts, [])
                with manager.acquire():
                    with socket.create_connection(("127.0.0.1", parts.port), timeout=3) as client:
                        auth = base64.b64encode((parts.username + ":" + parts.password).encode())
                        client.sendall(b"GET http://127.0.0.1:9/fixture HTTP/1.1\r\nHost: 127.0.0.1:9\r\nProxy-Authorization: Basic " + auth + b"\r\nConnection: close\r\n\r\n")
                        response = b""
                        while True:
                            part = client.recv(4096)
                            if not part:
                                break
                            response += part
                        self.assertIn(b"fixture", response)
                self.assertEqual(len(contacts), 1)
            finally:
                manager.shutdown()
                listener.close()
                thread.join(timeout=1)
            self.assertEqual(list(Path(directory).glob("cozone-proxy-*")), [])
            self.assertEqual(manager.status["core_count"], 0)


if __name__ == "__main__":
    unittest.main()
