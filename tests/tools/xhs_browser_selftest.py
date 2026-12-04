"""Drive the real hidden browser (engines/xhs_browser.XhsBrowser) against a local fake 小红书 profile page.

    python tests/tools/xhs_browser_selftest.py <scenario>...
    scenario: full | guest | captcha | nomore | login_redirect | csr | timeout | crash

No network: a local HTTP server on 127.0.0.1 serves a profile page whose server-rendered state lists the newest
30 notes and whose script asks ``/api/sns/web/v1/user_posted`` for the next page when it is scrolled to the
bottom (the real page signs that request itself; the fake one does not need to).  Prints one JSON line with
what the browser listed and what the server saw.  Used by tests/test_xhs_browser_local.py (in a subprocess,
because QtWebEngine is heavy and wants the main thread).

v0.11: every line also says which error the engine ends such a listing with (``engine_error``:
the ErrorKind of xiaohongshu_engine.browse_error -- need_verify for the captcha, need_login for a visitor / the
login page);
``timeout`` runs the ``full`` site with a tiny ``LIST_TIMEOUT`` (the 20-minute cap); a last ``captures`` line scans
the structure samples the browser wrote (engines/capture.py) for any id, token or nickname of the fake site.
v0.12: ``crash`` kills the page's render process (``renderProcessPid``) while ``list_next`` waits: it must say
``crashed`` within seconds (not after its time-outs), at once on the next call, and the next ``list_begin`` must load
the page again in a new render process.
v0.13: ``crash_marker`` runs the real engine listing (``XiaohongshuEngine._profile_browsed``, note pages stubbed) over
this browser three times on a fake clock; the render process is killed at the same depth in the first two (7 hours
apart): the folder's marker records that depth, rests after the second, and the third (incremental) run never
scrolls.  ``mem`` gives every card a cover (as the real page does) and compares each batch's memory reading
(``Batch.mem``) with an independent sample of the render process taken right after it; ``memcap`` sets a tiny
``MEM_CAP_MB``: ``list_next`` stops at once with ``mem_full``.
"""
from __future__ import annotations

import ctypes
import io
import json
import os
import signal
import struct
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

TOTAL = 95
UID = "6537bf67000000000400a948"
IDS = [f"6b{i:022x}" for i in range(TOTAL)]

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>本地测试 - 小红书</title>
<style>body{margin:0} section.note-item{height:260px;margin:8px;background:#eee}</style></head><body>
<div id="feeds"></div>
<script>window.__INITIAL_STATE__=%(state)s</script>
<script>
(function(){
  var st = window.__INITIAL_STATE__, q = st.user.noteQueries[0], cursor = q.cursor, more = q.hasMore, busy = false;
  var feeds = document.getElementById('feeds');
  function add(n){ for (var i = 0; i < n; i++){ var s = document.createElement('section'); s.className = 'note-item';
    %(cover)s feeds.appendChild(s); } }
  add(st.user.notes[0].length);
  var me = new XMLHttpRequest(); me.open('GET', '/api/sns/web/v2/user/me'); me.send();
  var oi = new XMLHttpRequest(); oi.open('GET', '/api/sns/web/v1/user/otherinfo?target_user_id=%(uid)s'); oi.send();
  window.addEventListener('scroll', function(){
    if (busy || !more) return;
    if (window.innerHeight + window.scrollY < document.documentElement.scrollHeight - 300) return;
    busy = true;
    var r = new XMLHttpRequest();
    r.open('GET', '/api/sns/web/v1/user_posted?num=30&cursor=' + cursor + '&user_id=%(uid)s&image_formats=jpg,webp');
    r.onloadend = function(){
      try { var d = JSON.parse(r.responseText).data; add(d.notes.length); cursor = d.cursor; more = d.has_more; }
      catch (e) { more = false; }
      busy = false;
    };
    r.send();
  });
})();
</script></body></html>"""


def state(scenario: str = "full") -> dict:
    cards = [{"id": i, "xsecToken": f"ABssr{n}=", "noteCard": {"noteId": i, "displayTitle": f"笔记 {n}",
             "type": "normal", "time": 1793529236000 - n * 86400000, "interactInfo": {"sticky": n == 0}}}
             for n, i in enumerate(IDS[:30])]
    user = {"loggedIn": scenario != "guest", "userPageData": {"basicInfo": {"nickname": "本地测试", "redId": "123"},
                                                              "posted": TOTAL},
            "notes": [cards, [], [], []], "noteQueries": [{"num": 30, "cursor": IDS[29], "hasMore": True}]}
    if scenario == "csr":            # no profile data in the page state: the page asks user/otherinfo
        user["userPageData"] = {}
    return {"user": user, "translate": {"originalCommentIds": "__SET__"}}


# v0.13 ``mem``: every card shows its own cover (a unique URL per card, 16 different pictures), as the real page does
COVER_JS = ("var im = new Image(); im.src = '/cover/' + feeds.children.length + '.png'; im.width = 270; "
            "im.height = 360; s.appendChild(im);")
_COVERS: dict = {}


def png(seed: int, w: int = 270, h: int = 360) -> bytes:
    rows = b"".join(b"\x00" + bytes(v for x in range(w) for v in ((x * 7 + y * 3 + seed * 13) & 255, (x + seed) & 255,
                                                                    (y * 5 + seed) & 255)) for y in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 1)) + chunk(b"IEND", b""))


def serve(scenario: str):
    seen = {"cookie": False, "posted": 0, "me": 0, "profile": 0, "covers": 0}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, status, body, ctype="application/json; charset=utf-8"):
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802 (http.server API)
            u = urlsplit(self.path)
            if "web_session=" in (self.headers.get("Cookie") or ""):
                seen["cookie"] = True
            if u.path.startswith("/user/profile/"):
                seen["profile"] += 1
                if scenario == "login_redirect":
                    self.send_response(302)
                    self.send_header("Location", "/login?redirectPath=x")
                    self.end_headers()
                    return
                st = json.dumps(state(scenario), ensure_ascii=False).replace('"__SET__"', "new Set([])")
                return self._send(200, PAGE % {"state": st, "uid": UID, "cover": COVER_JS if scenario == "mem" else ""},
                                  "text/html; charset=utf-8")
            if u.path.startswith("/cover/"):
                k = int(u.path.split("/")[2].split(".")[0]) % 16
                data = _COVERS.get(k) or _COVERS.setdefault(k, png(k))
                seen["covers"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            if u.path == "/login":
                return self._send(200, "<html><body>登录</body></html>", "text/html; charset=utf-8")
            if u.path == "/api/sns/web/v2/user/me":
                seen["me"] += 1
                guest = scenario == "guest"
                return self._send(200, json.dumps({"code": 0, "success": True, "msg": "成功",
                                                   "data": {"guest": guest, "nickname": "" if guest else "小号"}}))
            if u.path == "/api/sns/web/v1/user/otherinfo":
                return self._send(200, json.dumps({"code": 0, "success": True, "msg": "成功", "data": {
                    "basic_info": {"nickname": "接口昵称", "red_id": "456"}, "posted": TOTAL}}))
            if u.path == "/api/sns/web/v1/user_posted":
                seen["posted"] += 1
                if scenario == "guest":
                    return self._send(200, json.dumps({"code": -101, "success": False,
                                                       "msg": "无登录信息，或登录信息为空"}))
                if scenario == "captcha" and seen["posted"] >= 2:
                    return self._send(461, json.dumps({"code": 300011, "success": False, "msg": "需要验证"}))
                cur = parse_qs(u.query).get("cursor", [""])[0]
                start = IDS.index(cur) + 1 if cur in IDS else 0
                chunk = IDS[start:start + 30]
                more = start + 30 < TOTAL and scenario != "nomore"
                notes = [{"note_id": i, "xsec_token": f"ABapi{start + k}=", "type": "video" if k % 5 == 0 else "normal",
                          "display_title": f"笔记 {start + k}", "interact_info": {"sticky": False}}
                         for k, i in enumerate(chunk)]
                return self._send(200, json.dumps({"code": 0, "success": True, "msg": "成功", "data": {
                    "cursor": chunk[-1] if chunk else "", "has_more": more, "notes": notes}}))
            self._send(404, "{}")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen


def new_browser(XB):
    return XB.XhsBrowser(cookies=[{"name": "web_session", "value": "040069b0local", "domain": "127.0.0.1",
                                   "path": "/", "secure": False}], allow_hosts=("127.0.0.1",))


def main() -> int:
    """One browser for every scenario given (like a task that tries a second site with the same browser); the v0.13
    scenarios use browsers of their own, one per listing (as every task has its own)."""
    scenarios = sys.argv[1:] or ["full"]
    from cozone.engines import xhs_browser as XB

    XB.SCROLL_WAIT_MS = int(os.environ.get("OG_XHS_SCROLL_WAIT_MS") or 700)
    XB.SETTLE_MS = 1200
    XB.SCROLL_IDLE_MAX = 4
    br = new_browser(XB)
    try:
        for scenario in scenarios:
            print(json.dumps(run_scenario(XB, br, scenario), ensure_ascii=False), flush=True)
    finally:
        br.list_end()
        br.close()
    print(json.dumps(scan_captures(), ensure_ascii=False), flush=True)
    print("XHS_SELFTEST_DONE", flush=True)
    os._exit(0)          # Qt's teardown may hang once QtWebEngine was loaded (see tests/conftest.py)


def scan_captures() -> dict:
    """The structure samples the browser wrote: how many, which endpoints, and every value of the fake site that
    must never be in them (ids, tokens, nicknames, the session cookie)."""
    from cozone.engines import capture

    files = sorted(capture.captures_dir().rglob("*.json"))
    text = "".join(f.read_text("utf-8") for f in files)
    secrets = IDS + [UID, "040069b0local", "本地测试", "小号", "接口昵称", "ABssr0=", "ABapi30=", "127.0.0.1"]
    endpoints = sorted({json.loads(f.read_text("utf-8")).get("endpoint", "") for f in files})
    return {"scenario": "captures", "files": len(files), "endpoints": endpoints,
            "leaked": [s for s in secrets if s in text]}


def run_crash(br) -> dict:
    """v0.12: the render process dies while ``list_next`` waits for the page (as a v0.12 planning probe saw it)."""
    from PySide6.QtCore import QTimer

    srv, _ = serve("full")
    url = f"http://127.0.0.1:{srv.server_address[1]}/user/profile/{UID}?xsec_token=ABuser%3D&xsec_source=pc_note"
    out: dict = {"scenario": "crash"}
    try:
        b = br.list_begin(url, 30)
        pid = br.page.renderProcessPid()
        out["begin"] = {"cards": len(b.cards), "crashed": b.crashed, "pid": pid > 0}
        QTimer.singleShot(300, lambda: os.kill(pid, signal.SIGTERM))      # what the system does to a page out of memory
        t0 = time.monotonic()
        b = br.list_next()
        out["next"] = {"crashed": b.crashed, "has_more": b.has_more, "cards": len(b.cards),
                       "secs": round(time.monotonic() - t0, 2), "why": br.crashed}
        t0 = time.monotonic()
        b = br.list_next()
        out["again"] = {"crashed": b.crashed, "secs": round(time.monotonic() - t0, 2)}
        b = br.list_begin(url, 30)                                        # a new load: a new render process
        out["reopen"] = {"cards": len(b.cards), "crashed": b.crashed,
                         "new_pid": br.page.renderProcessPid() not in (0, pid)}
    finally:
        srv.shutdown()
    return out


def _kill_on(br, n: int) -> dict:
    """``br.list_next`` kills the render process (300 ms in, while the page is scrolled) on its ``n``-th call."""
    from PySide6.QtCore import QTimer

    calls = {"n": 0}
    real = br.list_next

    def list_next():
        calls["n"] += 1
        if calls["n"] == n:
            pid = br.page.renderProcessPid()
            QTimer.singleShot(300, lambda: os.kill(pid, signal.SIGTERM))
        return real()

    br.list_next = list_next
    return calls


def run_crash_marker(XB) -> dict:
    """v0.13: the real engine listing over this browser; the render process dies at the same depth (the second
    scroll: 60 notes) in two full scans 7 hours apart, then an incremental update runs.  Note pages and downloads are
    stubbed (every note counts as one that was there already, so the full scans' depth counts)."""
    import tempfile

    from cozone.core.events import Emitter, parse_line
    from cozone.core.models import TaskOptions, TaskSpec
    from cozone.engines import common
    from cozone.engines import xiaohongshu_engine as XE
    from cozone.engines import xiaohongshu_parse as X

    srv, _ = serve("full")
    site = f"http://127.0.0.1:{srv.server_address[1]}"
    out_dir = tempfile.mkdtemp(prefix="xhs_rounds_", dir=os.environ.get("APPDATA") or None)
    now = [1_800_000_000.0]
    real_clock, common.clock = common.clock, (lambda: now[0])
    runs = []
    try:
        for hours, stop in ((0, 0), (7, 0), (8, 10)):
            now[0] += hours * 3600
            eng = XE.XiaohongshuEngine()
            eng.spec = TaskSpec(url=X.profile_page_url(UID, "ABuser=", "pc_note", site=site), platform="xiaohongshu",
                                kind="profile", out_dir=out_dir, options=TaskOptions(stop_on_existing=stop, sleep=0))
            buf = io.StringIO()
            eng.em = Emitter(buf)
            eng.sites, eng.site, eng.logged_in = [site], site, True
            eng.sleep, eng.timeout, eng._ledgers = 0.0, 10.0, {}         # (what run() sets up)
            eng._fetch_note = lambda nid, token, source, prefer_h5=True: X.Note(note_id=nid, time_ms=1793529236000)
            eng._queue = lambda dl, folder, note: (1, 1)
            br = new_browser(XB)                          # (a task has a browser of its own)
            calls = _kill_on(br, 2 if stop == 0 else 0)
            try:
                eng._profile_browsed(UID, {"xsec_token": "ABuser=", "xsec_source": "pc_note"}, br)
            finally:
                del br.list_next
                br.list_end()
                br.close()
            evs = [parse_line(x) for x in buf.getvalue().splitlines() if x.strip()]
            warn = [e.get("msg", "") for e in evs if e.get("t") == "log" and e.get("level") == "warn"]
            info = [e.get("msg", "") for e in evs if e.get("t") == "log" and e.get("level") in ("info", "debug")]
            m = common.IncompleteMarker(os.path.join(out_dir, "xiaohongshu", "本地测试")).read()
            runs.append({"scrolls": calls["n"], "crashed": any(XE.BROWSER_CRASHED in w for w in warn),
                         "rest_told": any("下次完整扫描" in w for w in warn + info),
                         "resting_note": any("每 7 天完整扫描一次" in x for x in info + warn),
                         "kind": m.get("kind"), "depth": m.get("depth"), "stuck": m.get("stuck"),
                         "resting": common._resting(m)})
    finally:
        common.clock = real_clock
        srv.shutdown()
    return {"scenario": "crash_marker", "runs": runs}


def _private_mb(pid: int):
    """The render process's private bytes, read here on its own (an outside sample to compare with)."""
    from ctypes import wintypes

    class PMC(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                    ("PrivateUsage", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
    h = k32.OpenProcess(0x0400 | 0x0010, False, pid)          # PROCESS_QUERY_INFORMATION | PROCESS_VM_READ
    if not h:
        return None
    try:
        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        if not psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
            return None
        return round(pmc.PrivateUsage / 1048576, 1)
    finally:
        k32.CloseHandle(h)


def run_mem(XB) -> dict:
    """v0.13: a bigger profile whose cards carry covers; every batch's reading against an outside sample."""
    global TOTAL, IDS
    old = TOTAL, IDS
    br = new_browser(XB)
    TOTAL = 300
    IDS = [f"6b{i:022x}" for i in range(TOTAL)]
    srv, seen = serve("mem")
    url = f"http://127.0.0.1:{srv.server_address[1]}/user/profile/{UID}?xsec_token=ABuser%3D&xsec_source=pc_note"
    rows = []
    try:
        b = br.list_begin(url, 30)
        pid = br.page.renderProcessPid()
        listed = len(b.cards)
        rows.append({"listed": listed, "mem": b.mem, "outside": _private_mb(pid)})
        while b.has_more and b.issue is None and not b.crashed and len(rows) < 20:
            b = br.list_next()
            listed += len(b.cards)
            rows.append({"listed": listed, "mem": b.mem, "outside": _private_mb(pid)})
    finally:
        TOTAL, IDS = old
        srv.shutdown()
        br.list_end()
        br.close()
    return {"scenario": "mem", "rows": rows, "covers": seen.get("covers", 0)}


def run_memcap(XB) -> dict:
    """v0.13: a renderer above MEM_CAP_MB: list_next stops at once (``mem_full``), no scrolling."""
    srv, seen = serve("full")
    url = f"http://127.0.0.1:{srv.server_address[1]}/user/profile/{UID}?xsec_token=ABuser%3D&xsec_source=pc_note"
    cap = XB.MEM_CAP_MB
    XB.MEM_CAP_MB = 1.0
    br = new_browser(XB)
    try:
        b = br.list_begin(url, 30)
        posted = seen["posted"]
        n = br.list_next()
        out = {"begin_cards": len(b.cards), "mem_full": n.mem_full, "has_more": n.has_more, "cards": len(n.cards),
               "asked": seen["posted"] - posted}
    finally:
        XB.MEM_CAP_MB = cap
        srv.shutdown()
        br.list_end()
        br.close()
    return {"scenario": "memcap", **out}


def run_scenario(XB, br, scenario: str) -> dict:
    from cozone.engines import xiaohongshu_engine as XE

    if scenario == "crash":
        return run_crash(br)
    if scenario == "crash_marker":
        return run_crash_marker(XB)
    if scenario == "mem":
        return run_mem(XB)
    if scenario == "memcap":
        return run_memcap(XB)
    srv, seen = serve("full" if scenario == "timeout" else scenario)
    port = srv.server_address[1]
    out: dict = {"scenario": scenario}
    limit = XB.LIST_TIMEOUT
    if scenario == "timeout":
        XB.LIST_TIMEOUT = 0.5               # the cap runs out while the page settles: list_next stops at once
    try:
        b = br.list_begin(f"http://127.0.0.1:{port}/user/profile/{UID}?xsec_token=ABuser%3D&xsec_source=pc_note", 30)
        out["begin"] = {"cards": len(b.cards), "has_more": b.has_more, "guest": b.guest, "me": b.me,
                        "issue": b.issue.kind if b.issue else "", "masked": b.masked,
                        "nickname": b.profile.nickname if b.profile else "",
                        "posted": b.profile.posted if b.profile else None,
                        "sticky_first": bool(b.cards and b.cards[0].sticky), "url_path": urlsplit(b.url).path}
        ids = [c.note_id for c in b.cards]
        tokens = [c.token for c in b.cards]
        steps = []
        while b.has_more and b.issue is None and len(steps) < 10:
            b = br.list_next()
            steps.append({"cards": len(b.cards), "has_more": b.has_more, "idle": b.idle,
                          "issue": b.issue.kind if b.issue else "", "pages": b.pages, "timed_out": b.timed_out})
            ids += [c.note_id for c in b.cards]
            tokens += [c.token for c in b.cards]
        err = XE.browse_error(b.issue, b.guest)            # what the engine ends this listing with (v0.11)
        out.update(steps=steps, n_ids=len(ids), unique=len(set(ids)), in_order=ids == IDS[:len(ids)],
                   api_tokens=sum(1 for t in tokens if t.startswith("ABapi")), seen=seen, n_cookies=br.n_cookies,
                   engine_error=err.kind.value if err is not None else "")
    finally:
        XB.LIST_TIMEOUT = limit
        srv.shutdown()
    return out


if __name__ == "__main__":
    sys.exit(main())
