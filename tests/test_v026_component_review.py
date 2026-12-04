"""Concrete regression cases for the first v0.26 component-review repairs."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import textwrap
import time
from types import SimpleNamespace

import pytest

from cozone.core.proxy_store import ProxyStore, ProxyStoreError
from cozone.core.proxy_subscriptions import (ProxySubscriptionError, parse_subscription_report,
                                              validate_node, validate_url)
from cozone.core import resource_transport as transport

ROOT = Path(__file__).resolve().parents[1]


def sample(name="fixture", password="synthetic-secret"):
    return {"proxies": [{"name": name, "type": "http", "server": "example.invalid", "port": 8080,
                         "username": "fixture-user", "password": password}]}


class SyntheticVault:
    """Not production crypto; exercise serialized envelope quotas and read counts."""
    def __init__(self):
        self.reads = 0
    def protect(self, data):
        return base64.b64encode(data).decode("ascii")
    def unprotect(self, text):
        self.reads += 1
        return base64.b64decode(text, validate=True)


def test_final_encrypted_envelope_quota_keeps_previous_readable_file(tmp_path, monkeypatch):
    from cozone.core import proxy_store
    monkeypatch.setattr(proxy_store, "MAX_STORE_BYTES", 1200)
    store = ProxyStore(tmp_path / "private" / "vault", secrets_backend=SyntheticVault())
    store.confirm(store.preview(json.dumps(sample())))
    before = store.path.read_bytes()
    assert len(before) < 1200
    more = store.preview(json.dumps(sample("large", "x" * 1000)))
    with pytest.raises(ProxyStoreError, match="上限"):
        store.confirm(more)
    assert store.path.read_bytes() == before
    assert len(store.nodes()) == 1


def test_same_path_instances_share_lock_and_stale_preview_cannot_overwrite(tmp_path):
    path = tmp_path / "private" / "vault"
    one = ProxyStore(path, secrets_backend=SyntheticVault())
    two = ProxyStore(path, secrets_backend=SyntheticVault())
    assert one._lock is two._lock
    first = one.preview(json.dumps(sample("one")))
    stale = two.preview(json.dumps(sample("two")))
    one.confirm(first)
    with pytest.raises(ProxyStoreError, match="过期"):
        two.confirm(stale)
    assert [node.name for node in two.nodes()] == ["one"]


def test_two_actual_processes_cannot_both_commit_the_same_revision(tmp_path):
    path = tmp_path / "private" / "vault"
    code = textwrap.dedent('''
        import sys,json,base64
        sys.path.insert(0, sys.argv[1])
        from cozone.core.proxy_store import ProxyStore,ProxyStoreError
        class Vault:
            def protect(self,b):return base64.b64encode(b).decode()
            def unprotect(self,s):return base64.b64decode(s)
        store=ProxyStore(sys.argv[2],secrets_backend=Vault())
        preview=store.preview(json.dumps({'proxies':[{'name':sys.argv[3],'type':'http','server':'example.invalid','port':8080}]}))
        print('ready',flush=True)
        assert sys.stdin.readline().strip()=='go'
        try:
            store.confirm(preview);print('saved',flush=True)
        except ProxyStoreError:
            print('refused',flush=True)
    ''')
    processes = []
    outcomes = []
    try:
        for label in ("one", "two"):
            process = subprocess.Popen([sys.executable, "-I", "-B", "-X", "utf8", "-c", code,
                                        str(ROOT), str(path), label], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            processes.append(process)
            assert process.stdout.readline().strip() == b"ready"
        for process in processes:
            process.stdin.write(b"go\n")
            process.stdin.flush()
        for process in processes:
            out, error = process.communicate(timeout=15)
            assert process.returncode == 0, error.decode("utf-8", "replace")
            outcomes.append(out.strip().decode("ascii"))
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()
            handle = getattr(process, "_handle", None)
            if handle is not None:
                handle.Close()
    assert sorted(outcomes) == ["refused", "saved"]
    assert len(ProxyStore(path, secrets_backend=SyntheticVault()).nodes()) == 1


@pytest.mark.parametrize("uri", [
    "https://fixture:secret@example.invalid:0#zero",
    "socks5://fixture:secret@example.invalid:0#zero",
    "trojan://secret@example.invalid:0#zero",
    "vless://00000000-0000-4000-8000-000000000001@example.invalid:0?encryption=none#zero",
])
def test_explicit_uri_port_zero_is_refused(uri):
    report = parse_subscription_report(uri)
    assert not report.nodes and len(report.diagnostics) == 1


@pytest.mark.parametrize("cipher,size", [("2022-blake3-aes-128-gcm", 16),
                                         ("2022-blake3-aes-256-gcm", 32),
                                         ("2022-blake3-chacha20-poly1305", 32)])
def test_shadowsocks_2022_local_key_format_is_validated(cipher, size):
    node = {"name": "fixture", "type": "ss", "server": "example.invalid", "port": 443,
            "cipher": cipher, "password": "not-valid-base64"}
    with pytest.raises(ProxySubscriptionError, match="base64"):
        validate_node(node)
    node["password"] = base64.b64encode(bytes(size - 1)).decode()
    with pytest.raises(ProxySubscriptionError, match="base64"):
        validate_node(node)
    node["password"] = base64.b64encode(bytes(range(size))).decode()
    assert validate_node(node).record()["password"] == node["password"]


@pytest.mark.parametrize("url", ["https://@example.invalid/sub", "https://example.invalid/a\\b",
                                 "https://example.invalid/x\x7f"])
def test_private_subscription_url_policy_matches_actual_transport(url):
    with pytest.raises(ProxySubscriptionError):
        validate_url(url)


def test_proxy_https_tunnel_retries_checked_target_ips_with_original_sni(monkeypatch):
    targets, sni, closed = [], [], []
    class Sock:
        def settimeout(self, value):
            pass
        def connect(self, address):
            assert address == ("127.0.0.1", 38080)
        def close(self):
            closed.append(self)
    monkeypatch.setattr(transport.socket, "socket", lambda *args: Sock())
    monkeypatch.setattr(transport.ssl, "create_default_context", lambda: SimpleNamespace(
        wrap_socket=lambda sock, server_hostname: (sni.append(server_hostname), sock)[1]))
    checked = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, (ip, 443))
               for ip in ("8.8.8.8", "1.1.1.1")]
    proxy = {"addresses": [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("127.0.0.1", 38080))],
             "authorization": "Basic only-fixture"}
    conn = transport._PinnedConnection("example.invalid", 443, checked, "https", time.monotonic() + 2,
                                      lambda: False, proxy)
    def tunnel():
        assert conn._tunnel_headers["Proxy-Authorization"] == "Basic only-fixture"
        targets.append(conn._tunnel_host)
        if conn._tunnel_host == "8.8.8.8":
            raise OSError("synthetic first exit route unavailable")
    conn._tunnel = tunnel
    try:
        conn.connect()
        assert targets == ["8.8.8.8", "1.1.1.1"]
        assert conn.selected_ip == "1.1.1.1" and sni == ["example.invalid"]
        assert closed
    finally:
        conn.close()


@pytest.mark.parametrize("ok", [True, False])
def test_fetch_closes_original_windows_handle_while_observer_retains_popen(monkeypatch, ok):
    original = subprocess.Popen
    kept = []
    payload = {"ok": ok, "url": "https://example.invalid/", "status": 200,
               "headers": {}, "body": base64.b64encode(b"fixture").decode(),
               "kind": "ResourceFetchError", "error": "synthetic rejection"}
    code = "import json; print(" + repr(json.dumps(payload)) + ")"
    monkeypatch.setattr(transport, "_worker_command", lambda: [sys.executable, "-I", "-B", "-c", code])
    def observed(*args, **kwargs):
        process = original(*args, **kwargs)
        kept.append(process)
        return process
    monkeypatch.setattr(transport.subprocess, "Popen", observed)
    if ok:
        assert transport.fetch("https://example.invalid/").body == b"fixture"
    else:
        with pytest.raises(transport.ResourceFetchError):
            transport.fetch("https://example.invalid/")
    assert len(kept) == 1 and kept[0].returncode == 0
    assert all(pipe.closed for pipe in (kept[0].stdin, kept[0].stdout) if pipe is not None)
    if os.name == "nt":
        assert kept[0]._handle.closed


def test_proxy_gui_reload_uses_one_fresh_decryption_snapshot(tmp_path):
    code = textwrap.dedent('''
        import sys,json,base64
        from pathlib import Path
        sys.path.insert(0,sys.argv[1])
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import Qt
        from cozone.core.proxy_core import ProxyManager
        from cozone.core.proxy_store import ProxyStore
        from cozone.gui.proxy_manager_dialog import ProxyManagerDialog
        class Vault:
            reads=0
            def protect(self,b):return base64.b64encode(b).decode()
            def unprotect(self,s):self.reads+=1;return base64.b64decode(s)
        app=QApplication([])
        manager=ProxyManager(work_dir=Path(sys.argv[2])/'manager')
        vault=Vault();manager.store=ProxyStore(Path(sys.argv[2])/'vault'/'store',secrets_backend=vault)
        def add(name):
            manager.store.confirm(manager.store.preview(json.dumps({'proxies':[{'name':name,'type':'http','server':'example.invalid','port':8080}]})))
        add('one')
        dialog=ProxyManagerDialog(manager=manager)
        vault.reads=0;dialog._reload()
        assert vault.reads==1, vault.reads
        assert dialog.table.rowCount()==1
        assert dialog.status_label.textFormat()==Qt.PlainText
        assert dialog.preview_label.textFormat()==Qt.PlainText
        add('two')
        vault.reads=0;dialog._reload()
        assert vault.reads==1 and dialog.subscription_combo.count()==2
        snapshot=manager.store.snapshot()
        assert all(set(row)=={'id','name','count','refreshable'} for row in snapshot['subscriptions'])
        dialog.shutdown();dialog.close();manager.shutdown()
    ''')
    process = subprocess.Popen([sys.executable, "-I", "-B", "-X", "utf8", "-c", code, str(ROOT), str(tmp_path)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        out, error = process.communicate(timeout=20)
        assert process.returncode == 0, (out + error).decode("utf-8", "replace")
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()
        handle = getattr(process, "_handle", None)
        if handle is not None:
            handle.Close()
