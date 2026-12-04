"""Real v0.26 resource-detail -> MainWindow admission -> BT worker workflow.

No production substitution: real MainWindow/Mixin, Scheduler, parser, transport,
worker process and guarded native Seeder. The only transport injection is the
explicit loopback fixture capability; worker feed/refresh/stdout are transparent
observation taps. Standalone child setup isolates all six environment paths
before importing any application or Qt module. No conftest import as a helper.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback

sys.path.insert(0, str(Path(__file__).resolve().parent))
from og_workflow_python import require_workflow_python, workflow_python  # noqa: E402  (portable interpreter choice)

ROOT = Path(__file__).resolve().parents[1]
PYTHON = workflow_python()
TEMP_ROOT = Path(tempfile.gettempdir()) / "og"
GROUP_BUDGET = 180
OUTER_BUDGET = 300


def test_resource_detail_right_click_to_real_capped_bt_completion():
    _run_workflow("explicit-peer", 0)


def test_same_hash_sources_retain_tracker_to_real_capped_bt_completion():
    _run_workflow("merged-tracker", 0)


def _run_workflow(discovery, global_kib):
    global PYTHON
    PYTHON = require_workflow_python(("PySide6", "libtorrent"), suite="v0.26 resource workflow")
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    evidence = Path(tempfile.mkdtemp(prefix="v026-resource-workflow-", dir=TEMP_ROOT))
    (evidence / "test-source.py").write_bytes(Path(__file__).read_bytes())
    env = dict(os.environ, OG_BT_LOOPBACK="1", QT_QPA_PLATFORM="offscreen", OG_VISITOR="0", OG_XHS_BROWSER="0",
               OG_TEST_PYTHON=str(PYTHON))
    # TMPDIR too: tempfile prefers it, and the owned-parse guard requires the
    # parser profile to stay inside the isolated evidence root.
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR"):
        folder = evidence / "isolated" / key
        folder.mkdir(parents=True)
        env[key] = str(folder)
    command = [str(PYTHON), "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
               "--workflow-child", discovery, str(global_kib), str(evidence)]
    with (evidence / "child.stdout.log").open("wb") as stdout, (evidence / "child.stderr.log").open("wb") as stderr:
        try:
            result = subprocess.run(command, cwd=evidence, env=env, stdout=stdout, stderr=stderr, timeout=OUTER_BUDGET)
            exit_record = {"returncode": result.returncode, "timeout": False, "command": command}
        except subprocess.TimeoutExpired:
            exit_record = {"returncode": None, "timeout": True, "command": command}
    (evidence / "child-exit.json").write_text(json.dumps(exit_record, ensure_ascii=False, indent=2), encoding="utf-8")
    print("RESOURCE_WORKFLOW_EVIDENCE=" + str(evidence), flush=True)
    summary_path = evidence / "result.json"
    summary = json.loads(summary_path.read_text("utf-8")) if summary_path.exists() else {}
    assert not exit_record["timeout"], f"workflow exceeded original 300s outer budget: {evidence}"
    assert exit_record["returncode"] == 0 and summary.get("ok"), (
        f"real resource workflow failed; immutable logs retained at {evidence}\n"
        + (evidence / "child.stderr.log").read_text("utf-8", errors="replace")[-8000:]
        + "\n" + json.dumps(summary, ensure_ascii=False, indent=2))


def _workflow_child(evidence, discovery="explicit-peer", global_kib=0):
    # All application/Qt imports occur strictly after validating six isolated roots.
    evidence = Path(evidence).resolve()
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        assert Path(os.environ[key]).resolve().is_relative_to(evidence)
    assert os.environ.get("OG_BT_LOOPBACK") == "1"
    sys.path.insert(0, str(ROOT))
    import ctypes
    from ctypes import wintypes
    import hashlib
    import html
    import importlib.util
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import ipaddress
    import logging
    import random
    import socket
    import struct
    import threading
    import time
    from urllib.parse import quote, urlsplit
    from tests.tools.v026_owned_parse_guard import owned_parse_command, owned_parse_spawn

    logging.basicConfig(filename=evidence / "application.log", level=logging.DEBUG,
                        encoding="utf-8", format="%(asctime)s %(threadName)s %(name)s %(levelname)s %(message)s")
    started = time.monotonic()
    group_until = started + GROUP_BUDGET
    records = {"python_network": [], "blocked_network": [], "subprocess_commands": [], "http": [], "fetches": [],
               "refresh": [], "worker_specs": [], "events": [], "task_changes": [], "tcp": [],
               "worker_process_tree": [], "receipts": [], "steps": [], "cleanup": {}}
    summary = {"ok": False, "group_budget_seconds": GROUP_BUDGET,
               "six_environment": {key: os.environ[key] for key in
                   ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")}}
    raw_procs = []
    parse_procs = []
    app = window = seed = server = server_thread = tracker = None
    raw_log = (evidence / "bt-worker.stdout.jsonl").open("wb")
    main_ident = threading.get_ident()
    observed_pids = {os.getpid()}
    worker_process_ids = set()
    process_tree_seen = set()
    last_tcp_sample = [0.0]
    ffmpeg_package = importlib.util.find_spec("imageio_ffmpeg")
    local_ffmpeg = ({path.resolve() for path in (Path(ffmpeg_package.origin).parent/"binaries").glob("ffmpeg*.exe")}
                    if ffmpeg_package and ffmpeg_package.origin else set())

    def step(name, **data):
        row = {"step": name, "elapsed": time.monotonic()-started, **data}
        records["steps"].append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)

    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    def audit(event, args):
        if event == "socket.getaddrinfo":
            host = args[0]
            records["python_network"].append({"event": event, "host": str(host)})
            if str(host) != "127.0.0.1":
                records["blocked_network"].append({"event":event,"host":str(host)})
                raise AssertionError("Workflow forbids non-loopback Python DNS: " + repr(host))
        elif event == "socket.connect":
            address = args[1]
            records["python_network"].append({"event": event, "address": repr(address)})
            if isinstance(address, tuple) and str(address[0]) != "127.0.0.1":
                records["blocked_network"].append({"event":event,"address":repr(address)})
                raise AssertionError("Workflow forbids non-loopback Python connect: " + repr(address))
        elif event == "subprocess.Popen":
            command = args[1]
            if isinstance(command, str):
                # Windows' audit event sees the already quoted command line,
                # even when production Popen was correctly called with argv.
                count = ctypes.c_int()
                parsed = shell32.CommandLineToArgvW(command, ctypes.byref(count))
                assert parsed
                try:
                    argv = [parsed[index] for index in range(count.value)]
                finally:
                    kernel32.LocalFree(parsed)
            else:
                argv = list(command)
            row = {"command": command if isinstance(command,str) else list(command), "argv":argv}
            records["subprocess_commands"].append(row)
            # Only the actual production Python helpers may start. No browser,
            # updater, downloaded BTSOU binary, shell, proxy core or account tool.
            if Path(str(argv[0])).resolve() != PYTHON.resolve():
                raise AssertionError("Unexpected executable in workflow: " + repr(command))
            pure_parse = owned_parse_command(argv, executable=PYTHON, root=ROOT, cwd=args[2])
            if "cozone.core.resource_parse_worker" in argv and not pure_parse:
                raise AssertionError("Unexpected parser helper command in workflow: " + repr(command))
            if not (any(flag in argv for flag in ("--worker", "--resource-fetch"))
                    or argv[1:] == ["-m", "cozone.core.resource_fetch_worker"] or pure_parse):
                raise AssertionError("Unexpected helper command in workflow: " + repr(command))

    sys.addaudithook(audit)

    original_popen = subprocess.Popen

    def observed_popen(command, *args, **kwargs):
        assert isinstance(command, (list, tuple)), "Workflow helpers require explicit argv before the Windows audit event"
        assert not args, "Workflow helpers require keyword process options"
        pure_parse = "cozone.core.resource_parse_worker" in command
        if pure_parse:
            assert owned_parse_spawn(command, executable=PYTHON, root=ROOT,
                                     options=kwargs, owned_temp_root=evidence)
        process = original_popen(command, *args, **kwargs)
        if pure_parse:
            parse_procs.append(process)
        return process

    subprocess.Popen = observed_popen

    class ProcessEntry(ctypes.Structure):
        _fields_ = [("size",wintypes.DWORD),("usage",wintypes.DWORD),("pid",wintypes.DWORD),
            ("heap",ctypes.c_size_t),("module",wintypes.DWORD),("threads",wintypes.DWORD),
            ("parent",wintypes.DWORD),("priority",wintypes.LONG),("flags",wintypes.DWORD),
            ("exe",wintypes.WCHAR*260)]

    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD,wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE,ctypes.POINTER(ProcessEntry)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE,ctypes.POINTER(ProcessEntry)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD,wintypes.BOOL,wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE,wintypes.DWORD,wintypes.LPWSTR,
                                                   ctypes.POINTER(wintypes.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE,ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    def refresh_worker_tree():
        # Windows venv's python.exe is a launcher, not the process owning the
        # native sockets. Observe its actual base-Python descendants read-only.
        # All termination still uses the original Popen HANDLE, never a PID.
        roots = {proc.pid for proc in raw_procs if proc.poll() is None}
        if not roots:
            return
        snapshot = kernel32.CreateToolhelp32Snapshot(2,0)
        assert snapshot not in (None,ctypes.c_void_p(-1).value)
        entry = ProcessEntry()
        entry.size = ctypes.sizeof(entry)
        parents = {}
        try:
            valid = kernel32.Process32FirstW(snapshot,ctypes.byref(entry))
            while valid:
                parents[int(entry.pid)] = int(entry.parent)
                valid = kernel32.Process32NextW(snapshot,ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snapshot)
        members = set(roots)
        while True:
            expanded = members | {pid for pid,parent in parents.items() if parent in members}
            if expanded == members:
                break
            members = expanded
        for pid in members:
            if pid in process_tree_seen:
                continue
            process = kernel32.OpenProcess(0x1000,False,pid)
            if not process:
                continue  # a short-lived process already exited before image lookup
            try:
                image = ctypes.create_unicode_buffer(32768)
                size = wintypes.DWORD(len(image))
                assert kernel32.QueryFullProcessImageNameW(process,0,image,ctypes.byref(size))
                image_path = Path(image.value).resolve()
                console_host = (Path(os.environ.get("SystemRoot","C:/Windows"))/"System32"/"conhost.exe").resolve()
                assert image_path in {PYTHON.resolve(),(Path(sys.base_prefix)/"python.exe").resolve(),console_host} | local_ffmpeg, image.value
            finally:
                kernel32.CloseHandle(process)
            process_tree_seen.add(pid)
            if image_path != console_host and image_path not in local_ffmpeg:
                worker_process_ids.add(pid)
            observed_pids.add(pid)
            role = ("os-console-host" if image_path == console_host else
                    "installed-local-ffmpeg-probe" if image_path in local_ffmpeg else "python-worker")
            records["worker_process_tree"].append({"elapsed":time.monotonic()-started,"pid":pid,
                "parent_pid":parents.get(pid),"image":str(image_path),"launcher":pid in roots,"role":role})

    def worker_tree_running():
        active = []
        for pid in worker_process_ids:
            process = kernel32.OpenProcess(0x1000,False,pid)
            if not process:
                continue
            try:
                code = wintypes.DWORD()
                assert kernel32.GetExitCodeProcess(process,ctypes.byref(code))
                if code.value == 259:
                    active.append(pid)
            finally:
                kernel32.CloseHandle(process)
        return active

    class TcpRow(ctypes.Structure):
        _fields_ = [(key, wintypes.DWORD) for key in
                    ("state", "local_addr", "local_port", "remote_addr", "remote_port", "pid")]

    get_tcp = ctypes.WinDLL("iphlpapi", use_last_error=True).GetExtendedTcpTable
    get_tcp.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
                        wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
    get_tcp.restype = wintypes.DWORD

    def sample_tcp():
        now = time.monotonic()
        if now-last_tcp_sample[0] < .2:
            return
        last_tcp_sample[0] = now
        refresh_worker_tree()
        size = wintypes.DWORD()
        result = get_tcp(None, ctypes.byref(size), False, 2, 5, 0)
        if result not in (0, 122) or not 4 <= size.value <= 8*1024*1024:
            raise AssertionError("TCP ownership table unavailable")
        buffer = ctypes.create_string_buffer(size.value)
        assert get_tcp(buffer, ctypes.byref(size), False, 2, 5, 0) == 0
        count = struct.unpack_from("<I", buffer.raw)[0]
        assert 4+count*ctypes.sizeof(TcpRow) <= size.value
        for index in range(count):
            row = TcpRow.from_buffer_copy(buffer, 4+index*ctypes.sizeof(TcpRow))
            if row.pid not in observed_pids:
                continue
            local = socket.inet_ntoa(struct.pack("<I", row.local_addr))
            remote = socket.inet_ntoa(struct.pack("<I", row.remote_addr))
            record = {"elapsed": now-started, "pid": int(row.pid), "state": int(row.state),
                      "local": local, "remote": remote,
                      "local_port": socket.ntohs(row.local_port & 0xffff),
                      "remote_port": socket.ntohs(row.remote_port & 0xffff)}
            records["tcp"].append(record)
            assert local in ("0.0.0.0", "127.0.0.1") and remote in ("0.0.0.0", "127.0.0.1"), record

    try:
        from PySide6.QtCore import QTimer, Qt
        from PySide6.QtGui import QContextMenuEvent
        from PySide6.QtTest import QSignalSpy, QTest
        from PySide6.QtWidgets import QApplication, QMenu
        from cozone import __version__
        from cozone.core import scheduler as scheduler_module
        from cozone.core import torrent_meta as TM
        from cozone.core.resource_models import ResourceSource
        from cozone.core.resource_transport import fetch
        from cozone.core.settings import Settings
        from cozone.gui.bt_notice import NOTICE_VERSION
        from cozone.gui.main_window import MainWindow
        from tests.bt_local import MiniTracker, Seeder, assert_loopback

        app = QApplication([])
        app.setQuitOnLastWindowClosed(False)

        def spin(predicate, seconds, label):
            until = min(group_until, time.monotonic()+seconds)
            while not predicate():
                if time.monotonic() >= until:
                    raise AssertionError("Condition deadline: " + label)
                app.processEvents()
                sample_tcp()
                QTest.qWait(10)  # pump actual queued Qt signals; never an arbitrary rate-proof sleep
            app.processEvents()
            return True

        # Legal synthetic payload with genuine hand-written BEP 3 SHA1 hashes.
        # Seeder is unlimited; an elapsed lower bound therefore tests the
        # downloader's real cap rather than an intentionally slow serving peer.
        blob = random.Random(260026).randbytes(4*1024*1024)
        piece_length = 64*1024
        metainfo = {b"info": {b"name": b"workflow.bin", b"length": len(blob),
            b"piece length": piece_length,
            b"pieces": b"".join(hashlib.sha1(blob[i:i+piece_length]).digest()
                                for i in range(0,len(blob),piece_length))}}
        if discovery == "merged-tracker":
            tracker = MiniTracker()
            metainfo[b"announce"] = tracker.url.encode("ascii")
        torrent = TM.bencode(metainfo)
        info = TM.read_torrent(torrent)
        seed_root = evidence / "seed"
        seed_root.mkdir()
        (seed_root / "workflow.bin").write_bytes(blob)
        (evidence / "fixture.torrent").write_bytes(torrent)
        seed = Seeder(torrent, seed_root, up_kb=0)
        bare_magnet = "magnet:?xt=urn:btih:" + info.btih
        if tracker is not None:
            magnet = bare_magnet + "&tr=" + quote(tracker.url, safe="")
            spin(lambda: tracker.announces[info.btih] >= 1, 10, "real seeder tracker announce")
            assert any(row["port"] == seed.port and row["info_hash"] == info.btih
                       for row in tracker.requests)
        else:
            magnet = TM.magnet_uri(info) + "&x.pe=" + seed.peer
        expected_hash = hashlib.sha256(blob).hexdigest()
        step("unlimited_loopback_seeder_ready", peer=seed.peer, bytes=len(blob), sha256=expected_hash)

        class HttpServer(ThreadingHTTPServer):
            daemon_threads = True

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                path = urlsplit(self.path).path
                records["http"].append({"path": self.path, "client": self.client_address[0],
                                        "elapsed": time.monotonic()-started})
                assert self.client_address[0] == "127.0.0.1"
                if path in ("/search/bare", "/search/rich"):
                    found = bare_magnet if path.endswith("/bare") else magnet
                    text = ('<html><body><article class="result"><h2>workflow fixture</h2><a href="' + html.escape(found, quote=True)
                            + '">workflow fixture</a><span>4 MiB</span></article></body></html>')
                elif path == "/search":
                    # Deliberately NO magnet or hash in search results.
                    text = '<html><body><article class="result"><a href="/detail/fixture">workflow fixture</a><span>4 MiB</span></article></body></html>'
                elif path == "/detail/fixture":
                    text = '<html><body><h1>workflow fixture</h1><a href="'+html.escape(magnet, quote=True)+'">磁力链接</a><span>4 MiB</span></body></html>'
                else:
                    self.send_error(404)
                    return
                body = text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = HttpServer(("127.0.0.1",0), Handler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True, name="workflow-http-fixture")
        server_thread.start()
        origin = f"http://127.0.0.1:{server.server_address[1]}"
        source = ResourceSource("loopback-workflow", "本机合法资源夹具", origin+"/search?q={keyword}&page={page}",
                                division='<article class="result">', next_page="只有一页")
        sources = (source,)
        if tracker is not None:
            # The controller's single physical request slot preserves source
            # order: first a bare identity, then the sole reported endpoint.
            sources = tuple(ResourceSource("loopback-" + kind, "本机同哈希夹具 " + kind,
                origin + "/search/" + kind + "?q={keyword}&page={page}",
                division='<article class="result">', next_page="只有一页") for kind in ("bare", "rich"))

        def fixture_fetch(url, **kwargs):
            assert threading.get_ident() != main_ident, "real transport must remain off GUI thread"
            assert urlsplit(url).hostname == "127.0.0.1" and kwargs.get("proxy_url") is None
            row = {"url": url, "thread": threading.current_thread().name, "started": time.monotonic()-started}
            records["fetches"].append(row)
            try:
                result = fetch(url, allow_loopback=True, **kwargs)  # real owned production HTTP worker
            except BaseException as error:
                row["error"] = f"{type(error).__name__}: {error}"
                raise
            row.update(status=result.status, body_sha256=hashlib.sha256(result.body).hexdigest(),
                       ended=time.monotonic()-started, response_url=result.url)
            return result

        settings = Settings(out_dir=str(evidence/"downloads"), max_tasks=1,
            check_updates=False, auto_update_kernel=False, health_probe=False, health_probe_scope="off",
            watch_clipboard=False, restore_tasks=False, sub_auto_hours=0, use_system_proxy=False,
            auto_retry=0, min_free_gb=0, tray_notify=False, minimize_to_tray=False,
            bt_dht=False, bt_lsd=False, bt_upnp=False, bt_pex=False, bt_keep_awake=False,
            bt_pick_files=False, bt_notice_ack=NOTICE_VERSION, bt_down_kb=0, bt_up_kb=0,
            global_download_kb=global_kib,
            last_seen_version=__version__, onboarding_state="done")
        settings.save()
        window = MainWindow(settings)
        window.show()
        original_change = window.sched.on_change

        def changed(state):
            records["task_changes"].append({"elapsed": time.monotonic()-started,
                "id": state.id, "status": state.status, "canceled": state.canceled,
                "xfer_done": state.xfer_done, "xfer_total": state.xfer_total,
                "message": state.message})
            original_change(state)
        window.sched.on_change = changed
        original_refresh = window.sched.refresh_spec

        def refresh(spec):
            before = spec.to_dict()
            original_refresh(spec)
            records["refresh"].append({"before": before, "after": spec.to_dict()})
        window.sched.refresh_spec = refresh
        original_feed = scheduler_module.feed_spec

        class StdoutTap:
            def __init__(self, stream, pid):
                self.stream, self.pid = stream, pid
            def __getattr__(self, name):
                return getattr(self.stream, name)
            def __iter__(self):
                from cozone.core.events import parse_line
                for raw in self.stream:
                    raw_log.write(raw)
                    raw_log.flush()
                    event = parse_line(raw.decode("utf-8", "replace"))
                    records["events"].append({"elapsed": time.monotonic()-started, "pid": self.pid, "event": event})
                    yield raw

        def feed(proc, spec):
            # Pure observer, then call the unchanged real feed_spec. The real
            # scheduler chose/refreshed/admitted/spawned this worker itself.
            observed_pids.add(proc.pid)
            raw_procs.append(proc)
            records["worker_specs"].append({"elapsed": time.monotonic()-started,
                "pid": proc.pid, "spec": spec.to_dict()})
            proc.stdout = StdoutTap(proc.stdout, proc.pid)
            return original_feed(proc, spec)
        scheduler_module.feed_spec = feed

        capture_text = "抓取输入保持不变 / synthetic local fixture 260026"
        window.input.setPlainText(capture_text)
        window.set_workspace("resources")
        widget = window._resource_search_widget
        controller = widget.controller
        assert window._resource_proxy_manager.state == "stopped"
        assert window._resource_proxy_manager.endpoint is None
        controller._fetcher = fixture_fetch  # explicit fixture loopback adapter; no fake parser/controller
        controller.set_sources(sources)
        widget.keyword.setText("workflow")
        request_spy = QSignalSpy(widget.download_requested)
        context_spy = QSignalSpy(widget.table.customContextMenuRequested)
        QTest.mouseClick(widget.start_button, Qt.MouseButton.LeftButton)
        spin(lambda: controller.state == "finished" and (widget.model.rowCount() == 1 or
             any(value.get("error") for value in controller._statuses.values())), 30, "real search result")
        # Controller completion precedes the widget's 45ms batched model flush.
        # Wait for equal snapshots rather than a tracker-specific success value
        # so the unfixed product fails the endpoint assertion immediately.
        spin(lambda: widget._pending_hits is None and widget.model.loaded_hits == controller.hits,
             5, "latest controller results flushed to model")
        assert widget.model.rowCount() == 1, {"rows":widget.model.rowCount(), "sources":controller._statuses,
                                             "fetches":records["fetches"], "status":widget.status.text()}
        listed = widget.model.hit_at(0)
        assert not window.sched.tasks
        if tracker is None:
            assert not listed.downloadable and not listed.magnet and listed.detail_url == origin+"/detail/fixture", listed
            assert len(records["http"]) == 1 and records["http"][0]["path"].startswith("/search?")
            step("real_html_list_parsed_detail_only", key=listed.key, detail_url=listed.detail_url)
        else:
            assert [urlsplit(row["url"]).path for row in records["fetches"]] == ["/search/bare", "/search/rich"]
            raw = controller._raw
            assert len(raw) == 2 and raw[0].source_id == sources[0].id and raw[1].source_id == sources[1].id
            assert raw[0].magnet == bare_magnet and TM.parse_magnet(raw[1].magnet).trackers == [tracker.url]
            assert len(controller.hits) == widget.model.rowCount() == 1
            assert {source.name for source in sources}.issubset(listed.sources), listed.sources
            merged = TM.parse_magnet(listed.magnet)
            assert merged.trackers == [tracker.url], "same-hash deduplication lost the only discovery endpoint"
            assert not merged.peers and not merged.web_seeds
            assert not TM.torrent_path(info.ident).exists(), "tracker workflow must start without cached metainfo"
            step("same_hash_bare_then_rich_tracker_survived_real_search_merge", magnet=listed.magnet)

        index = widget.model.index(0,0)
        point = widget.table.visualRect(index).center()
        chosen = {}
        menu_deadline = time.monotonic()+5

        def activate_actual_menu():
            popup = QApplication.activePopupWidget()
            if not isinstance(popup, QMenu):
                if time.monotonic() < menu_deadline:
                    QTimer.singleShot(5, activate_actual_menu)
                return
            candidates = [action for action in popup.actions() if "限速下载（256 KiB/s）" in action.text()]
            if len(candidates) != 1:
                chosen["error"] = [action.text() for action in popup.actions()]
                popup.close()
                return
            action = candidates[0]
            chosen["text"] = action.text()
            action.triggered.connect(lambda: chosen.update(triggered=True))
            QTest.mouseClick(popup, Qt.MouseButton.LeftButton, pos=popup.actionGeometry(action).center())

        QTimer.singleShot(0, activate_actual_menu)
        QTest.mouseClick(widget.table.viewport(), Qt.MouseButton.RightButton, pos=point)
        if context_spy.count() == 0:
            # QtTest/offscreen does not synthesize OS context-menu delivery on
            # all builds. Deliver the real Qt right-click context event, not a
            # replacement callback or direct MainWindow download invocation.
            event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point, widget.table.viewport().mapToGlobal(point))
            QApplication.sendEvent(widget.table.viewport(), event)
        spin(lambda: chosen.get("triggered") or "error" in chosen, 6, "actual context QAction")
        assert chosen.get("triggered") and context_spy.count() >= 1, chosen
        spin(lambda: bool(getattr(window,"_last_resource_admissions",())), 30, "MainWindow admission receipt")
        receipts = window._last_resource_admissions
        records["receipts"] = [receipt.__dict__ for receipt in receipts]
        assert len(receipts) == 1 and receipts[0].status == "added" and receipts[0].task_id, receipts
        assert request_spy.count() == 1
        emitted_hits, cap = request_spy.at(0)
        assert cap == 256 and len(emitted_hits) == 1 and emitted_hits[0].info_hash == info.ident
        if tracker is None:
            assert listed.key in emitted_hits[0].origin_keys
            assert any(urlsplit(item["url"]).path == "/detail/fixture" for item in records["fetches"])
        else:
            assert listed.key == emitted_hits[0].key
        assert all(row["thread"] != "MainThread" for row in records["fetches"])
        task = window.sched.tasks[receipts[0].task_id]
        assert task.spec.options.bt["resource_down_kb"] == task.spec.options.bt["down_kb"] == 256
        assert window.input.toPlainText() == capture_text
        step("real_mixin_received_atomic_scheduler_receipt", task_id=task.id, cap_kib=cap, action=chosen["text"])
        spin(lambda: records["worker_specs"] and any(
            row["event"].get("t") == "transfer" and row["event"].get("got",0)>0
            for row in records["events"]), 35, "native BT payload progress")
        outgoing = records["worker_specs"][0]["spec"]
        assert outgoing["options"]["bt"]["resource_down_kb"] == outgoing["options"]["bt"]["down_kb"] == 256
        assert outgoing.get("proxy") is None and outgoing.get("cookies") is None
        assert outgoing["options"]["dry_run"] is False
        if tracker is not None:
            worker_magnet = TM.parse_magnet(outgoing["url"])
            assert worker_magnet.trackers == [tracker.url]
            assert not worker_magnet.peers and not worker_magnet.web_seeds
            assert not outgoing["options"]["bt"].get("peers")
            assert all(outgoing["options"]["bt"][key] is False for key in ("dht", "pex", "lsd", "upnp"))
            assert any(row["info_hash"] == info.btih and row["client"] == "127.0.0.1"
                       and row["port"] > 0 and row["port"] != seed.port
                       and seed.port in row["returned_ports"] for row in tracker.requests), tracker.requests
        assert records["refresh"] and all(row["after"]["options"]["bt"]["resource_down_kb"] == 256
                                          and row["after"]["options"]["bt"]["down_kb"] == 256
                                          for row in records["refresh"])
        before_close = task.xfer_done
        assert not task.canceled and task.status == scheduler_module.RUNNING
        controller.cancel()
        widget.shutdown()
        assert controller.state == "closed" and widget._closed
        assert not task.canceled and task.status == scheduler_module.RUNNING
        assert window.input.toPlainText() == capture_text
        step("search_cancel_and_shutdown_did_not_cancel_admitted_bt", bytes_done=before_close)
        spin(lambda: task.status in (scheduler_module.DONE, scheduler_module.FAILED, scheduler_module.CANCELED),
             80, "real rate-capped download completion")
        assert task.status == scheduler_module.DONE and not task.canceled, task.to_dict()
        spin(lambda: all(proc.poll() is not None for proc in raw_procs), 10, "original worker process exit")
        spin(lambda: not any(thread.is_alive() for threads in window.sched._task_threads.values() for thread in threads),
             10, "real scheduler task ownership retirement")
        target = Path(settings.bt_root()) / "workflow.bin"
        assert target.is_file() and target.stat().st_size == len(blob)
        actual_hash = hashlib.sha256(target.read_bytes()).hexdigest()
        assert actual_hash == expected_hash
        feed_at = records["worker_specs"][0]["elapsed"]
        final_events = [row for row in records["events"] if row["event"].get("t") == "done"]
        assert final_events and all(row["event"].get("t") != "error" for row in records["events"])
        if tracker is not None:
            assert {"metadata", "downloading"} <= {row["event"].get("state")
                for row in records["events"] if row["event"].get("t") == "transfer"}
        elapsed = final_events[-1]["elapsed"] - feed_at
        # Allow an extremely generous 2 MiB startup burst (8 seconds of quota).
        # Four MiB still cannot pass this bound if the resource cap was merely
        # displayed in options but actual local payload ran unlimited.
        minimum = (len(blob)-2*1024*1024)/(256*1024)
        assert elapsed >= minimum, {"elapsed":elapsed,"minimum":minimum,"bytes":len(blob)}
        assert window.input.toPlainText() == capture_text
        assert len(window.sched.tasks) == 1
        assert all(proc.returncode == 0 for proc in raw_procs)
        assert len(parse_procs) == 2, "search page and selected detail must use real pure parser processes"
        assert all(proc.returncode == 0 and proc._handle.closed for proc in parse_procs)
        assert all(proc.stdin.closed and proc.stdout.closed and proc.stderr is None for proc in parse_procs)
        seed.pump()
        assert_loopback(seed.session)
        assert any(row["pid"] in worker_process_ids and row["remote"] == "127.0.0.1"
                   and row["state"] == 5 for row in records["tcp"]), "No observed established native worker loopback TCP"
        spin(lambda: not worker_tree_running(), 5, "native worker launcher descendants exited")
        assert all(ipaddress.ip_address(row["remote"]).is_loopback or row["remote"] == "0.0.0.0"
                   for row in records["tcp"])
        summary.update(ok=True, bytes=len(blob), expected_sha256=expected_hash, actual_sha256=actual_hash,
            discovery=discovery, global_download_kib=global_kib,
            destination=str(target), task_id=task.id, cap_kib=256, measured_feed_to_done_seconds=elapsed,
            conservative_minimum_seconds=minimum, worker_exit_codes=[proc.returncode for proc in raw_procs],
            context_signal_count=context_spy.count(), download_signal_count=request_spy.count(),
            main_capture_text_unchanged=True, native_worker_established_loopback_observed=True,
            native_worker_tree_exited=not worker_tree_running(),
            worker_bt_caps={key:outgoing["options"]["bt"][key] for key in ("down_kb","resource_down_kb")},
            scheduler_refresh_preserved_cap=True,
            parse_processes=[dict(pid=proc.pid, returncode=proc.returncode, handle_closed=proc._handle.closed)
                             for proc in parse_procs],
            worker_process_tree=records["worker_process_tree"],
            seeder_addresses=sorted(seed.session.addresses), seeder_violations=seed.session.violations,
            search_closed_while_bt_running=True, proxy_core_stayed_stopped=window._resource_proxy_manager.state == "stopped")
        step("download_finished_hash_and_rate_proof", elapsed=elapsed, lower_bound=minimum, sha256=actual_hash)
        if tracker is not None:
            records["tracker_requests"] = list(tracker.requests)
            summary.update(tracker_url=tracker.url, merged_sources=list(listed.sources),
                worker_has_no_explicit_peers=True,
                tracker_discovered_seed_ports=sorted({port for row in tracker.requests
                    if row["port"] != seed.port for port in row["returned_ports"]}))
    except BaseException as error:
        summary.update(ok=False, error=f"{type(error).__name__}: {error}", traceback=traceback.format_exc())
        print(summary["traceback"], file=sys.stderr, flush=True)
    finally:
        if window is not None:
            try:
                window._quitting = True
                window._quit_force = True
                window.close()  # actual production closeEvent -> _shutdown
                records["cleanup"]["window_exit_saved"] = bool(getattr(window,"_exit_saved",False))
                if app is not None:
                    app.processEvents()
            except BaseException:
                records["cleanup"]["window_error"] = traceback.format_exc()
                summary["ok"] = False
        for proc in raw_procs:
            try:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)
                records["cleanup"].setdefault("worker_exits",[]).append({"pid":proc.pid,"rc":proc.returncode})
                for pipe in (proc.stdin,proc.stdout,proc.stderr):
                    if pipe is not None:
                        pipe.close()
            except BaseException:
                records["cleanup"]["worker_error"] = traceback.format_exc()
                summary["ok"] = False
        if seed is not None:
            try:
                seed.close()
                records["cleanup"]["seeder_closed"] = seed.session.ses is None
            except BaseException:
                records["cleanup"]["seeder_error"] = traceback.format_exc()
                summary["ok"] = False
        if tracker is not None:
            try:
                tracker.close()
                records["cleanup"]["tracker_thread_stopped"] = not tracker.thread.is_alive()
                if tracker.thread.is_alive():
                    summary["ok"] = False
            except BaseException:
                records["cleanup"]["tracker_error"] = traceback.format_exc()
                summary["ok"] = False
        if server is not None:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2)
            records["cleanup"]["http_thread_stopped"] = not server_thread.is_alive()
        raw_log.close()
        if summary.get("ok") and not all(records["cleanup"].get(key) is True for key in
                                         ("window_exit_saved","seeder_closed","http_thread_stopped")):
            summary.update(ok=False,error="Incomplete actual workflow cleanup",cleanup=records["cleanup"])
        if tracker is not None and summary.get("ok") and not records["cleanup"].get("tracker_thread_stopped"):
            summary.update(ok=False,error="Incomplete tracker cleanup",cleanup=records["cleanup"])
        summary["elapsed_total"] = time.monotonic()-started
        summary["python_off_loopback_attempts"] = len(records["blocked_network"])
        summary["records"] = {key:len(value) for key,value in records.items() if isinstance(value,list)}
        (evidence/"observations.json").write_text(json.dumps(records,ensure_ascii=False,indent=2),encoding="utf-8")
        (evidence/"result.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding="utf-8")
        print("WORKFLOW_RESULT="+json.dumps(summary,ensure_ascii=False),flush=True)
    return 0 if summary["ok"] else 1


if __name__ == "__main__" and "--workflow-child" in sys.argv:
    exit_code = _workflow_child(sys.argv[-1], sys.argv[-3], int(sys.argv[-2]))
    # Worker exits, native seeder close, HTTP thread retirement and production
    # window cleanup have already been observed. Avoid unrelated Qt singleton
    # destructor hangs after this standalone offscreen test has finished.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(exit_code)
