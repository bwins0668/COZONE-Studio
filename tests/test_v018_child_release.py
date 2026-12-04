"""A long gallery of queued children closes each owned session before admitting the next one."""
from __future__ import annotations

import re
import ctypes
import os
import gc
import json
import socket
import subprocess
import sys
import weakref
from pathlib import Path

import requests

import site_server as SS
from cozone.engines import gdl_runner as GDL
from test_contracts_v018_engines import CDN, FAKE, install_gdl, make_em, spec_of


def test_twelve_hundred_children_have_bounded_live_sessions(og_tmp, child_env):
    # Qt tests intentionally disable cyclic GC in their shared interpreter. gallery-dl's own Job binds
    # extractor.config to extractor._config_shared (a self-cycle), retaining closed CookieJar RLocks until GC.
    # Real download workers are separate non-Qt interpreters; measure the unchanged handle budget there.
    script = (
        "import sys; from pathlib import Path; sys.path.insert(0, 'tests'); "
        "from test_v018_child_release import _run_pressure; import pytest; "
        "patch=pytest.MonkeyPatch(); "
        "_run_pressure(Path(sys.argv[1]), patch)"
    )
    child = subprocess.run([sys.executable, "-X", "utf8", "-c", script, str(og_tmp)],
                           cwd=str(Path(__file__).resolve().parents[1]), env=child_env(),
                           capture_output=True, encoding="utf-8", timeout=60)
    assert child.returncode == 0, child.stdout + child.stderr
    result = json.loads(child.stdout.splitlines()[-1])
    assert result["api"] == result["skips"] == 1200 and result["peak_sessions"] <= 2
    assert result["peak_handles"] - result["baseline_handles"] <= 300
    assert result["peak_sockets"] <= 8 and result["unclosed_pools"] == 0


def _run_pressure(og_tmp, monkeypatch):
    from gallery_dl.extractor.common import Extractor, Message

    assert gc.isenabled() and "PySide6.QtWidgets" not in sys.modules, "match a real non-Qt download worker"
    sockets = weakref.WeakSet()
    socket_init = socket.socket.__init__
    def opened(sock, *args, **kwargs):
        socket_init(sock, *args, **kwargs)
        sockets.add(sock)
    monkeypatch.setattr(socket.socket, "__init__", opened)
    max_sockets, unclosed_pools = [0], [0]
    active, peak = set(), [0]
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        kernel.GetProcessHandleCount.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        def handles():
            count = ctypes.c_ulong()
            assert kernel.GetProcessHandleCount(kernel.GetCurrentProcess(), ctypes.byref(count))
            return count.value
    else:
        def handles():
            return 0
    baseline, max_handles = handles(), [handles()]
    server = SS.SiteServer()
    server.add("child.example.test", "/api", b"ok")
    api_url = server.url("child.example.test", "/api")
    init = Extractor._init_session
    close = requests.Session.close
    def created(ex):
        init(ex)
        active.add(id(ex.session))
        peak[0] = max(peak[0], len(active))
    def closed(session):
        active.discard(id(session))
        result = close(session)
        for adapter in session.adapters.values():
            if len(adapter.poolmanager.pools):
                unclosed_pools[0] += 1
        return result
    monkeypatch.setattr(Extractor, "_init_session", created)
    monkeypatch.setattr(requests.Session, "close", closed)
    class Child(Extractor):
        category, subcategory = "kid", "post"
        directory_fmt, filename_fmt, archive_fmt = ("{category}",), "{filename}.{extension}", "{id}"
        pattern = re.compile(r"https://child.example.test/(?P<id>\d+)")
        def items(self):
            self.request(api_url, interval=False)   # a keep-alive socket owned by this child's actual session
            max_handles[0] = max(max_handles[0], handles())
            max_sockets[0] = max(max_sockets[0], sum(sock.fileno() >= 0 for sock in list(sockets)))
            kw = {"id": self.groups[0], "filename": "same", "extension": "jpg", "user": "alice"}
            yield Message.Directory, "", kw
            yield Message.Url, f"https://{CDN}/same.jpg", kw
    def items(ex):
        for n in range(1200):
            yield Message.Queue, f"https://child.example.test/{n}", {"_extractor": Child}
            assert len(active) == 1, "the preceding child's session outlived its job"
    install_gdl(monkeypatch, FAKE, items)
    folder = og_tmp / "x" / "alice"
    folder.mkdir(parents=True)
    (folder / "same.jpg").write_bytes(b"J" * 100)
    em, _ = make_em()
    try:
        with SS.local_only(server):
            GDL.run_gallery_dl(spec_of(FAKE + "/user/a", og_tmp, "x", stop_on_existing=0), em,
                               directory=["x", "{user}"], filename="{filename}.{extension}")
    finally:
        server.close()
    assert em.skip == 1200 and em.fail == 0 and peak[0] <= 2 and not active
    assert server.count("child.example.test", "/api") == 1200
    assert max_handles[0] - baseline <= 300, (baseline, max_handles[0])
    assert max_sockets[0] <= 8 and unclosed_pools[0] == 0
    print(json.dumps({"api": server.count("child.example.test", "/api"), "skips": em.skip,
                      "peak_sessions": peak[0], "baseline_handles": baseline, "peak_handles": max_handles[0],
                      "peak_sockets": max_sockets[0], "unclosed_pools": unclosed_pools[0]}))
