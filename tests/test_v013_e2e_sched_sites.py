"""v0.13 end to end through the scheduler, part 0: the worker child of tests/test_v013_e2e_sched.py.

The fake sites of tests/test_v012_e2e_sites.py (imported, never edited: ``_bili`` / ``_weibo`` / ``_x``, the socket
guard, ``hold``) plus one hook of its own, read from the same site file:

* ``bilibili.hold_detail`` {图文 id: file}: the detail request of that 图文 waits (at most 60 s) until the file exists;
  ``<file>.waiting`` says it is waiting - a 取消 then lands inside the 图文 phase, after the 图文 before it were laid
  out.

This module stays light (no Qt, no pytest): every worker the scheduler starts imports it.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import test_v012_e2e_sites as SITES

TESTS = Path(__file__).resolve().parent
DETAIL = "/x/polymer/web-dynamic/v1/detail"


def worker_command(code_root: Path | str = SITES.ROOT) -> list[str]:
    """The worker the scheduler starts (``scheduler.worker_command`` returns ``(this, None)``)."""
    code = ("import sys; sys.path[:0] = [{root!r}, {tests!r}]; import test_v013_e2e_sched_sites as T; "
            "raise SystemExit(T.child_main())").format(root=str(code_root), tests=str(TESTS))
    return [sys.executable, "-X", "utf8", "-c", code]


def _hold_opus(site: dict, BLE) -> None:
    """``bilibili.hold_detail``: wrap the fake B站 session (``SITES._bili`` made it) so that detail waits."""
    hold = {str(k): str(v) for k, v in ((site.get("bilibili") or {}).get("hold_detail") or {}).items()}
    if not hold:
        return
    sess = BLE.make_session(None)
    real = sess.respond

    def respond(method, url, kw):
        if urlparse(url).path == DETAIL:
            path = hold.get(str(dict(kw.get("params") or {}).get("id") or ""))
            if path:
                Path(path + ".waiting").write_text(str(os.getpid()), "utf-8")
                end = time.monotonic() + 60
                while not os.path.exists(path) and time.monotonic() < end:
                    time.sleep(0.05)
        return real(method, url, kw)

    sess.respond = respond


def child_main() -> int:
    """``SITES.child_main`` with the hook above: guard, fake sites, then ``omnigrab --worker`` with the TaskSpec from
    stdin."""
    SITES._guard_sockets(os.environ.get(SITES.NETLOG_ENV, ""))
    try:
        site = json.loads(Path(os.environ[SITES.SITE_ENV]).read_text("utf-8"))
    except (KeyError, OSError, ValueError):
        site = {}
    data = sys.stdin.buffer.read()
    try:
        url = str(json.loads(data.decode("utf-8-sig")).get("url") or "")
    except ValueError:
        url = ""
    from cozone.engines import bilibili_engine as BLE
    from cozone.engines import weibo_engine as WBE
    from cozone.engines import x_engine as XE

    SITES._bili(site, BLE)
    SITES._weibo(site, WBE)
    SITES._x(site, XE, url)
    _hold_opus(site, BLE)
    if "x.com/" not in url.lower():
        SITES._hold(site, url)
    SITES.hand_on_spec(data)
    sys.argv = [sys.argv[0], "--worker"]
    from cozone.__main__ import main

    return int(main() or 0)


# ====================================================================== self-test of the hook
def test_the_hold_waits_for_its_file_and_nothing_else_waits(og_tmp):
    import threading
    import types

    class Sess:
        def respond(self, method, url, kw):
            return f"{method} {urlparse(url).path} {dict(kw.get('params') or {}).get('id', '')}"

    sess = Sess()
    hold = og_tmp / "hold"
    _hold_opus({"bilibili": {"hold_detail": {"42": str(hold)}}}, types.SimpleNamespace(make_session=lambda s: sess))
    api = "https://api.bilibili.com"
    assert sess.respond("GET", api + DETAIL, {"params": {"id": "7"}}) == f"GET {DETAIL} 7", "another 图文: at once"
    assert sess.respond("GET", api + "/x/polymer/web-dynamic/v1/opus/feed/space", {}).startswith("GET /x/polymer")
    out: list = []
    t = threading.Thread(target=lambda: out.append(sess.respond("GET", api + DETAIL, {"params": {"id": "42"}})))
    t.start()
    end = time.monotonic() + 10
    while not Path(f"{hold}.waiting").exists() and time.monotonic() < end:
        time.sleep(0.01)
    assert Path(f"{hold}.waiting").exists() and t.is_alive() and out == []
    hold.write_text("go", "utf-8")
    t.join(10)
    assert out == [f"GET {DETAIL} 42"]
    # no hold on the site: the session is left alone
    plain = Sess()
    _hold_opus({"bilibili": {}}, types.SimpleNamespace(make_session=lambda s: plain))
    assert "respond" not in vars(plain)
