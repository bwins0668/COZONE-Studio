"""Shared Douyin signing service: ONE hidden QtWebEngine signer (``DyBrowser``) kept
alive in a small local process and used by every download task.

Why: each task is its own worker process, and starting the hidden Chromium costs
12-25 s. With this service only the first homepage / collection task pays it;
later tasks (e.g. the ones a subscription refresh starts in a row) connect in a
few milliseconds.

    COZONE.exe --dy-service            (python -m cozone --dy-service)
    COZONE.exe --dy-service --spawn    launcher: starts the above detached and exits

The service listens on 127.0.0.1:<os-chosen port> and writes
``%APPDATA%\\COZONE\\dy_service.json`` = ``{port, token, pid, started}``.
Protocol: newline-delimited JSON, one request ``{token, op, args}`` -> one reply
``{ok, result}`` or ``{ok: false, error, etype}``. Browser requests are served one
at a time (there is one browser) but any number of connections may be open;
``ping`` is answered immediately even while the browser is busy.
Ops: ``ping``, ``open``, ``get_json``, ``list_begin`` / ``list_next`` / ``list_end``,
``shutdown`` (see ``DyService._dispatch``).
``open`` reuses an already loaded douyin.com page for any other douyin.com URL
(the signature does not depend on the page), so later tasks skip the page load too.
The ``list_*`` ops drive the page-driven (scroll) listing of ``DyBrowser``; they belong
to the client that called ``list_begin`` (``cid``) until ``list_end``.  v0.11: one scroll session at a time and
no take-over -- a ``list_begin`` of another client, or an ``open`` that would switch the browser to other
cookies / another proxy, is answered ``ListBusy`` while a session runs, and the client asks again every few
seconds (``LIST_WAIT_MAX`` at most; it logs once a minute so its task keeps reporting).  A session ends with
``list_end``, when the owner's connection closes, or after ``LIST_STALE`` seconds without a list_* call of its
owner.
One browser = one cookie / proxy profile (``_profile_key``): ``open`` / ``list_begin`` send the
client's cookies and switch the browser when they differ; ``get_json`` sends the profile key only
and gets ``ProfileChanged`` when another task switched the browser meanwhile (e.g. an anonymous
task next to a logged-in one) -- the client then reopens its page with its own cookies and retries,
so a request is never signed with another task's login state.
Memory (v0.8, measured in docs/dy_service_memory.md): after ``OG_DY_RELEASE`` seconds
(default 45) without requests the hidden page is released (``close``: the browser and its
0.5-1.3 GB renderer process go away, the service stays at ~120 MB); the next request reloads
the page, a ``get_json`` for a page released meanwhile is reopened transparently.
The service exits after ``OG_DY_IDLE`` seconds (default 180, v0.7: 600) without requests or
on ``shutdown`` and removes the json file.

Client side: ``connect_browser()`` returns a ``DyServiceClient`` with the same
surface the engine uses on ``DyBrowser`` (``open / get_json / wait / close /
ready_url / has_login_cookie / api_timeout``). When the service cannot be
started or used it falls back to an in-process ``DyBrowser``; in the lite build
(no QtWebEngine) it raises ``BrowserUnavailable`` like before.
Set ``OG_DY_SERVICE=0`` to disable the service and always use the in-process signer.

v0.12: a browser whose render process died (``DyBrowser.crashed``) is dropped by the main loop between two requests
(``_swap_crashed``, never inside the nested event loop that noticed it); the next request gets a new one (a
``get_json`` reopens the last page in it).  The client raises ``BrowserCrashed`` for such a request.
``logs/dy_service.log`` keeps the logs of the last ``LOG_KEEP`` starts (``.1`` = the one before), the diagnostics
bundle packs them.

v0.13: after every signed request and every listing batch the page's memory (renderer private bytes, works on the page:
``DyBrowser.memory``) goes into dy_service.log and back to the client (``mem``), which hands it to the task log; the
end of a scroll session logs it once more.  A page whose renderer grew past ``MEM_CAP_MB`` (1.5 GB,
``OG_DY_MEM_CAP_MB``) is swapped for a fresh one between two requests (never inside a scroll session); the next
request loads it again.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import random
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from .dy_sign import (LOGIN_COOKIES, BrowserCrashed, BrowserUnavailable, CaptchaRequired, _env_num, browser_available,
                      mem_text)

HOST = "127.0.0.1"
DEFAULT_IDLE = 180.0          # seconds without a request before the service exits (v0.7: 600)
DEFAULT_RELEASE = 45.0        # seconds without a request before the hidden page is released (see release())
RELEASE_MODES = ("close", "blank", "freeze", "discard")
SPAWN_TIMEOUT = 40.0          # how long a client waits for a freshly spawned service
PING_TIMEOUT = 3.0
OP_TIMEOUT = 240.0            # client read timeout for open / get_json
_PROTO = 1
MAX_REQUEST_BYTES = 1 << 20   # one request line (JSON) is at most 1 MiB
MAX_CONNECTIONS = 8           # concurrent client connections (one browser serves them in turn)
ALLOWED_HOSTS = ("douyin.com", "iesdouyin.com")   # the only sites the hidden browser may be pointed at
# v0.11 one scroll session at a time (module docstring)
LIST_STALE = 120.0            # s without a list_* call of the owner -> its session ends
LIST_WAIT_MAX = _env_num("OG_DY_LIST_WAIT", 1500.0)   # s a client waits for its turn (scroll budget + margin)
LIST_WAIT_POLL = 3.0          # s between two asks (+ up to 1 s jitter)
LIST_WAIT_NOTE = 60.0         # s between two 「仍在排队」 log lines of a waiting client
LOG_KEEP = 3                  # v0.12: dy_service.log of this start + .1 / .2 of the earlier ones
LOG_CAP = 5 * 1024 * 1024     # v0.12: a log that grows past this during one run starts over as .1
# v0.13: a renderer above this many MB is swapped for a fresh page between two requests (0 = never)
MEM_CAP_MB = _env_num("OG_DY_MEM_CAP_MB", 1536.0)
MEM_WHAT = "抖音"             # the mem_text label of the signer page


class ProfileChanged(RuntimeError):
    """``get_json`` for a cookie / proxy profile the shared browser no longer uses (another task switched it)."""


class ListBusy(RuntimeError):
    """Another client's page-scroll listing runs: this request has to wait (never takes the session over)."""


def url_allowed(url: str) -> bool:
    """True for https?://(*.)douyin.com|iesdouyin.com/... (the service signs for Douyin only)."""
    from urllib.parse import urlparse

    try:
        u = urlparse(str(url or ""))
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme in ("http", "https") and any(host == d or host.endswith("." + d) for d in ALLOWED_HOSTS)


def pid_alive(pid: int) -> bool:
    """Is a process with this pid still running? (never signals it)"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259                   # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


# ====================================================================== shared helpers
def _app_dir() -> Path:
    from ..core.settings import app_dir

    return app_dir()


def state_file() -> Path:
    return _app_dir() / "dy_service.json"


def _lock_file() -> Path:
    return _app_dir() / "dy_service.lock"


def _log_file() -> Path:
    from ..core.settings import logs_dir

    return logs_dir() / "dy_service.log"


def read_state() -> Optional[dict]:
    try:
        d = json.loads(state_file().read_text("utf-8"))
        if isinstance(d, dict) and int(d.get("port") or 0) > 0 and d.get("token"):
            return d
    except (OSError, ValueError, TypeError):
        pass
    return None


def _write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), "utf-8")
    os.replace(tmp, path)


def _cookie_list(cookiejar) -> list[dict]:
    """Serialise the douyin cookies of a ``http.cookiejar`` jar (or any iterable of
    cookie-like objects) so they can travel to the service."""
    out = []
    for ck in cookiejar or ():
        dom = getattr(ck, "domain", "") or ""
        if "douyin" not in dom and "bytedance" not in dom:
            continue
        out.append({"name": ck.name, "value": ck.value or "", "domain": dom,
                    "path": getattr(ck, "path", "/") or "/", "secure": bool(getattr(ck, "secure", False))})
    out.sort(key=lambda c: (c["domain"], c["name"]))
    return out


def _profile_key(proxy: Optional[str], cookies: list[dict]) -> str:
    raw = json.dumps({"proxy": proxy or "", "cookies": cookies}, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


class _Cookie:
    """Minimal cookie object with the attributes ``DyBrowser`` reads."""

    __slots__ = ("name", "value", "domain", "path", "secure")

    def __init__(self, d: dict):
        self.name = d.get("name", "")
        self.value = d.get("value", "")
        self.domain = d.get("domain", "")
        self.path = d.get("path", "/") or "/"
        self.secure = bool(d.get("secure"))


def _send_request(sock: socket.socket, req: dict, timeout: float) -> dict:
    sock.settimeout(timeout)
    sock.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
    buf = bytearray()
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            raise ConnectionError("连接已关闭")
        buf += chunk
        if buf.endswith(b"\n"):
            break
    return json.loads(buf.decode("utf-8"))


def ping(port: int, token: str, timeout: float = PING_TIMEOUT) -> Optional[dict]:
    """Return the service's ping result, or None when it is not reachable."""
    try:
        with socket.create_connection((HOST, int(port)), timeout=timeout) as s:
            r = _send_request(s, {"token": token, "op": "ping", "args": {}}, timeout)
        return r.get("result") if r.get("ok") else None
    except (OSError, ValueError):
        return None


def live_state() -> Optional[dict]:
    """The json state if it points to a service that answers a ping, else None."""
    st = read_state()
    if st and ping(st["port"], st["token"]) is not None:
        return st
    return None


# ====================================================================== server
class _Req:
    __slots__ = ("op", "args", "reply", "done")

    def __init__(self, op: str, args: dict):
        self.op, self.args = op, args
        self.reply: dict = {}
        self.done = threading.Event()


def _default_browser_factory(proxy, cookiejar, log):
    from .dy_sign import DyBrowser

    if not proxy:
        # DyBrowser only *sets* an application proxy; clear one left by a previous profile
        try:
            from PySide6.QtNetwork import QNetworkProxy

            QNetworkProxy.setApplicationProxy(QNetworkProxy(QNetworkProxy.NoProxy))
        except Exception:  # noqa: BLE001
            pass
    return DyBrowser(ua=None, proxy=proxy, cookiejar=cookiejar, log=log)


class DyService:
    """Hosts one browser and serves ``DyServiceClient`` requests sequentially.

    ``browser_factory(proxy, cookiejar, log)`` must return an object with the
    ``DyBrowser`` surface; tests inject a fake. ``use_qt=False`` runs a plain
    Python loop instead of a QApplication (for fakes that need no Qt)."""

    def __init__(self, browser_factory: Callable = None, idle: float = None, use_qt: Optional[bool] = None,
                 log: Callable[[str], None] = None, tick: float = 0.05, release: float = None):
        self.factory = browser_factory or _default_browser_factory
        env_idle = os.environ.get("OG_DY_IDLE")
        self.idle = float(idle if idle is not None else (env_idle if env_idle else DEFAULT_IDLE))
        self.use_qt = browser_available() if use_qt is None else use_qt
        env_rel = os.environ.get("OG_DY_RELEASE")
        self.release_after = float(release if release is not None else (env_rel if env_rel else DEFAULT_RELEASE))
        mode = (os.environ.get("OG_DY_RELEASE_MODE") or "close").strip().lower()
        self.release_mode = mode if mode in RELEASE_MODES else "close"
        self.released = False      # the page / browser was released while idle (next request reloads)
        self.n_released = 0
        self._reopen: Optional[tuple] = None   # (url, proxy, cookies) of the page to restore on demand
        self._profile_args: tuple = (None, [])
        self._log = log or (lambda m: None)
        self.tick = tick
        self.token = secrets.token_hex(16)
        self.port = 0
        self.pid = os.getpid()
        self.started = time.time()
        self._q: "queue.Queue[_Req]" = queue.Queue()
        self._alive = False
        self._busy = False
        self._last = time.monotonic()
        self._srv: Optional[socket.socket] = None
        self._threads: list[threading.Thread] = []
        self.browser = None
        self.profile = ""
        self.n_requests = 0
        self.exit_reason = ""
        self._app = None
        self._list_cid = ""  # client that owns the current page-driven listing (list_begin … list_end)
        self._list_last = 0.0  # monotonic time of the owner's last list_* call (LIST_STALE)
        self._conns = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.n_crashed = 0   # v0.12: browsers dropped because their render process died (_swap_crashed)
        self.n_recycled = 0  # v0.13: pages swapped because their renderer grew past MEM_CAP_MB (_recycle_big)

    # ------------------------------------------------------------ lifecycle
    def start(self) -> None:
        """Bind, write the state file and start the acceptor thread (no loop yet)."""
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.bind((HOST, 0))
        self._srv.listen(16)
        self._srv.settimeout(0.5)
        self.port = self._srv.getsockname()[1]
        self._alive = True
        _write_json_atomic(state_file(), {"port": self.port, "token": self.token, "pid": self.pid,
                                          "started": self.started, "proto": _PROTO})
        t = threading.Thread(target=self._accept_loop, name="dy-service-accept", daemon=True)
        t.start()
        self._threads.append(t)
        self._log(f"抖音签名服务已启动 127.0.0.1:{self.port} (pid {self.pid}, 空闲 {self.idle:.0f}s 后退出)")

    def serve_forever(self) -> str:
        """start() + run the loop until shutdown / idle. Returns the exit reason."""
        if not self._alive:
            self.start()
        try:
            if self.use_qt:
                self._run_qt()
            else:
                while self._alive:
                    self._tick()
                    time.sleep(self.tick)
        finally:
            self._cleanup()
        return self.exit_reason

    def stop(self, reason: str = "stop") -> None:
        if self._alive:
            self.exit_reason = self.exit_reason or reason
        self._alive = False

    def _run_qt(self) -> None:
        from .dy_sign import qt_env_defaults

        qt_env_defaults()
        import PySide6.QtWebEngineWidgets  # noqa: F401  (must precede QApplication)
        from PySide6.QtCore import QCoreApplication, Qt, QTimer
        from PySide6.QtWidgets import QApplication

        if QCoreApplication.instance() is None:
            QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
            self._app = QApplication(["cozone-dy-service"])
        else:
            self._app = QCoreApplication.instance()
        self._app.setQuitOnLastWindowClosed(False)
        timer = QTimer()
        timer.setInterval(int(self.tick * 1000))

        def on_tick():
            self._tick()
            if not self._alive and not self._busy:
                timer.stop()
                self._app.quit()

        timer.timeout.connect(on_tick)
        timer.start()
        self._app.exec()

    def _cleanup(self) -> None:
        self._alive = False
        try:
            if self.browser is not None:
                self.browser.close()
        except Exception:  # noqa: BLE001
            pass
        self.browser = None
        try:
            if self._srv:
                self._srv.close()
        except OSError:
            pass
        # fail any queued request
        while True:
            try:
                r = self._q.get_nowait()
            except queue.Empty:
                break
            r.reply = {"ok": False, "error": "服务正在退出", "etype": "ServiceExiting"}
            r.done.set()
        try:
            st = read_state()
            if st and int(st.get("pid") or 0) == self.pid:
                state_file().unlink()
        except OSError:
            pass
        self._log(f"抖音签名服务退出 ({self.exit_reason or 'stopped'}, 共处理 {self.n_requests} 个请求)")

    # ------------------------------------------------------------ network threads
    def _accept_loop(self) -> None:
        while self._alive:
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if not self._conns.acquire(blocking=False):
                # connection cap: refuse at once instead of queueing threads without bound
                self._reply(conn, {"ok": False, "error": f"连接数过多（上限 {MAX_CONNECTIONS}）",
                                   "etype": "TooManyConnections"})
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            t = threading.Thread(target=self._serve_conn, args=(conn,), name="dy-service-conn", daemon=True)
            t.start()

    def _serve_conn(self, conn: socket.socket) -> None:
        cids: set[str] = set()       # listing sessions begun over this connection (ended when it closes)
        try:
            conn.settimeout(None)
            f = conn.makefile("rb")
            while self._alive:
                line = f.readline(MAX_REQUEST_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_REQUEST_BYTES or not line.endswith(b"\n"):
                    # over-long request (no newline within the limit): refuse and drop the connection
                    self._reply(conn, {"ok": False, "error": "请求过长", "etype": "ValueError"})
                    break
                try:
                    req = json.loads(line.decode("utf-8"))
                    if not isinstance(req, dict):
                        raise ValueError("bad request")
                except ValueError:
                    self._reply(conn, {"ok": False, "error": "无法解析请求", "etype": "ValueError"})
                    break
                if req.get("token") != self.token:
                    self._reply(conn, {"ok": False, "error": "token 无效", "etype": "PermissionError"})
                    break
                if req.get("op") == "ping":
                    # answered here, never queued: must stay instant while the browser is busy
                    if not self._reply(conn, {"ok": True, "result": self._ping_info()}):
                        break
                    continue
                r = _Req(str(req.get("op") or ""), req.get("args") or {})
                if r.op == "list_begin" and isinstance(r.args, dict) and r.args.get("cid"):
                    cids.add(str(r.args["cid"]))
                self._q.put(r)
                r.done.wait()
                sent = self._reply(conn, r.reply)
                if r.op == "shutdown" and r.reply.get("ok"):
                    self.stop("shutdown")  # only after the reply is on the wire
                    break
                if not sent:
                    break
        finally:
            try:
                conn.close()
            except OSError:
                pass
            if self._alive:
                for cid in cids:           # a worker that died mid-listing must not block the others
                    self._q.put(_Req("list_drop", {"cid": cid}))
            try:
                self._conns.release()
            except ValueError:
                pass

    @staticmethod
    def _reply(conn: socket.socket, obj: dict) -> bool:
        try:
            conn.sendall((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
            return True
        except OSError:
            return False

    # ------------------------------------------------------------ main-thread dispatcher
    def _tick(self) -> None:
        """Serve queued requests one at a time; called from the main (Qt) thread.
        Re-entrant calls (the browser runs nested event loops) return at once."""
        if self._busy:
            return
        self._busy = True
        try:
            self._swap_crashed()                      # (a page that died while the service was idle)
            while self._alive:
                try:
                    r = self._q.get_nowait()
                except queue.Empty:
                    break
                internal = r.op == "list_drop"        # queued by a closing connection: no client activity
                if not internal:
                    self._last = time.monotonic()
                    self.n_requests += 1
                try:
                    r.reply = {"ok": True, "result": self._dispatch(r.op, r.args)}
                except Exception as e:  # noqa: BLE001
                    r.reply = {"ok": False, "error": str(e) or type(e).__name__, "etype": type(e).__name__}
                self._swap_crashed()                  # v0.12: here, not inside the browser's nested event loop
                self._recycle_big()                   # v0.13: likewise between two requests
                if not internal:
                    self._last = time.monotonic()
                r.done.set()
            if self._list_cid and time.monotonic() - self._list_last > LIST_STALE:
                self._end_listing(f"页面滚动会话 {LIST_STALE:.0f} 秒没有动静，结束它（{self._list_cid}）")
            quiet = time.monotonic() - self._last
            if (self._alive and self.idle > 0 and quiet > self.idle
                    and self._q.empty()):
                self.stop("idle")
            elif self._alive and self._q.empty() and self._should_release(quiet):
                self._release()
        finally:
            self._busy = False

    # ------------------------------------------------------------ v0.12: a browser whose render process died
    def _swap_crashed(self) -> None:
        """The browser's render process died (``crashed``, set by its ``renderProcessTerminated`` handler): drop it at
        this safe point of the main loop; the next request makes a new one (``_browser_for``) and a ``get_json``
        reopens the page the clients last used (``_restore``)."""
        br = self.browser
        why = getattr(br, "crashed", "") if br is not None else ""
        if not why:
            return
        url = getattr(br, "ready_url", "") or ""
        self._reopen = (url, *self._profile_args) if url else self._reopen
        self.browser = None
        self.released = False
        self._list_cid = ""
        self.n_crashed += 1
        self._log(f"内置浏览器的页面进程意外退出（{why}），下一个请求换一个新的浏览器")
        try:
            br.close()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ v0.13: memory readings and the cap
    def _note_mem(self, br, batch: Optional[dict] = None, final: bool = False) -> dict:
        """The page's memory reading into dy_service.log (a batch's ``mem``, else the browser's ``last_mem``; ``final``:
        a fresh reading at the end of a scroll session); returned for the client.  Fakes without one: {}."""
        mem = batch.get("mem") if isinstance(batch, dict) else getattr(br, "last_mem", None)
        if final:
            read = getattr(br, "memory", None)
            try:
                mem = read() if callable(read) else None
            except Exception:  # noqa: BLE001 - a reading is a hint only
                mem = None
        if not isinstance(mem, dict) or not mem:
            return {}
        self._log(mem_text(MEM_WHAT, mem, final))
        return dict(mem)

    def _recycle_big(self) -> None:
        """A page whose renderer grew past ``MEM_CAP_MB`` (its last reading) is dropped between two requests, never
        inside a scroll session; the next request makes a new one and a ``get_json`` reopens the last page
        (``_restore``), as after a crash."""
        br = self.browser
        if br is None or self._list_cid or MEM_CAP_MB <= 0:
            return
        mb = (getattr(br, "last_mem", None) or {}).get("mb")
        if not isinstance(mb, (int, float)) or isinstance(mb, bool) or mb < MEM_CAP_MB:
            return
        url = getattr(br, "ready_url", "") or ""
        self._reopen = (url, *self._profile_args) if url else self._reopen
        self.browser = None
        self.released = False
        self.n_recycled += 1
        self._log(f"内置浏览器内存 {mb:.0f} MB，超过 {MEM_CAP_MB:.0f} MB：换一个新页面，下一个请求重新加载")
        try:
            br.close()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ idle release (memory)
    def _should_release(self, quiet: float) -> bool:
        if self.browser is None or self.released or self.release_after <= 0:
            return False
        # a listing session normally sends list_next every few seconds; give a stalled one longer
        need = max(self.release_after, 120.0) if self._list_cid else self.release_after
        return quiet > need

    def _release(self) -> None:
        """Idle for ``release_after`` s: drop the heavy douyin.com page. The renderer process
        (0.4-1 GB, and it keeps growing while the page sits there) goes away; the service and
        its port stay, and the next request reloads the page (~5-9 s instead of a ~12 s cold
        restart). ``close`` (default) deletes the browser, the other modes keep it
        (``DyBrowser.release``). Measured in docs/dy_service_memory.md."""
        br = self.browser
        url = getattr(br, "ready_url", "") or ""
        self._reopen = (url, *self._profile_args) if url else None
        self._list_cid = ""
        self.released = True
        self.n_released += 1
        try:
            if self.release_mode == "close" or not hasattr(br, "release"):
                br.close()
                self.browser = None
            else:
                br.release(self.release_mode)
        except Exception as e:  # noqa: BLE001
            self._log(f"释放空闲浏览器失败: {type(e).__name__}: {e}")
            self.browser = None
        self._log(f"空闲 {self.release_after:.0f}s，已释放隐藏页面以节省内存（{self.release_mode}），"
                  "下次请求时重新加载")

    def _restore(self):
        """The browser for an op that needs an already opened page (``get_json``): after an idle
        release, reopen the page the clients last used, transparently."""
        br = self.browser
        if (br is None or not getattr(br, "ready_url", "")) and self._reopen:
            url, proxy, cookies = self._reopen
            self._log(f"重新加载空闲时释放的页面 {url}")
            br = self._browser_for(proxy, cookies)
            br.open(url, 45)
        return br

    def _ping_info(self) -> dict:
        br = self.browser
        return {"pid": self.pid, "proto": _PROTO, "profile": self.profile,
                "ready_url": getattr(br, "ready_url", "") if br is not None else "",
                "has_login_cookie": bool(getattr(br, "has_login_cookie", False)) if br is not None else False,
                "busy": self._busy, "listing": bool(self._list_cid),
                "uptime": round(time.time() - self.started, 1), "requests": self.n_requests,
                "released": self.released, "n_released": self.n_released, "n_crashed": self.n_crashed,
                "n_recycled": self.n_recycled}

    @staticmethod
    def _warm_for(br, url: str) -> bool:
        """True when ``br`` already has a page of the same site open with its signing SDKs
        ready. Douyin's Argus signature does not depend on which douyin.com page issues
        the XHR (verified: a listing requested from the home page works), so a warm
        browser serves any user / collection without a ~3 s reload."""
        if os.environ.get("OG_DY_RELOAD") == "1":
            return False
        cur = getattr(br, "ready_url", "") or ""
        if not cur or not getattr(br, "env", None):
            return False
        from urllib.parse import urlparse

        return urlparse(cur).netloc == urlparse(url).netloc

    def _dispatch(self, op: str, a: dict):
        if op == "ping":
            return self._ping_info()
        if op == "shutdown":
            return {"pid": self.pid}  # the connection thread stops the service once the reply is sent
        if op == "open":
            url = str(a.get("url") or "")
            if not url_allowed(url):
                raise ValueError(f"签名服务只打开 douyin.com / iesdouyin.com 页面: {url[:80]}")
            if self._list_cid and _profile_key(a.get("proxy") or None, a.get("cookies") or []) != self.profile:
                # switching the browser to other cookies would end another task's scroll session: wait
                raise ListBusy("签名浏览器正被另一个任务用于页面滚动（另一组 cookies / 代理），排队等待")
            br = self._browser_for(a.get("proxy") or None, a.get("cookies") or [])
            if url != br.ready_url and self._warm_for(br, url):
                self._log(f"复用已加载的抖音页面 ({br.ready_url}) 为 {url} 签名")
                env = br.env
            else:
                env = br.open(url, float(a.get("timeout") or 45))
            return {"env": env, "ready_url": br.ready_url, "has_login_cookie": bool(br.has_login_cookie)}
        if op == "get_json":
            want = str(a.get("profile") or "")   # absent from older clients: no check
            if want and want != self.profile:
                raise ProfileChanged("签名浏览器正被另一组 cookies / 代理使用")
            if self._restore() is None:
                raise RuntimeError("浏览器尚未打开页面（请先调用 open）")
            path = str(a.get("path") or "")
            if "://" in path and not url_allowed(path):
                raise ValueError(f"签名服务只请求 douyin.com 接口: {path[:80]}")
            if a.get("timeout"):
                self.browser.api_timeout = float(a["timeout"])
            br = self.browser
            data = br.get_json(path, dict(a.get("params") or {}), float(a.get("timeout") or 0),
                               int(a.get("retries") or 3))
            mem = self._note_mem(br)                       # v0.13: the reading after the request (if any)
            return {"data": data, "mem": mem} if mem else {"data": data}
        if op in ("list_begin", "list_next", "list_end", "list_drop"):
            return self._dispatch_list(op, a)
        raise ValueError(f"未知操作: {op}")

    def _end_listing(self, why: str = "") -> None:
        """End the current scroll session (owner gone / stale); the page itself stays loaded."""
        if why:
            self._log(why)
        self._list_cid = ""
        if self.browser is not None:
            self._note_mem(self.browser, final=True)
            try:
                self.browser.list_end()
            except Exception:  # noqa: BLE001
                pass

    def _dispatch_list(self, op: str, a: dict):
        """Page-driven listing: the browser holds one scroll session at a time, owned by
        the client ``cid`` that began it; another client's ``list_begin`` gets ``ListBusy`` (v0.11)."""
        cid = str(a.get("cid") or "")
        if op == "list_drop":                    # the owner's connection closed
            if cid and cid == self._list_cid:
                self._end_listing(f"页面滚动会话的任务已断开，结束它（{cid}）")
            return {"ended": True}
        if op == "list_begin":
            if not url_allowed(str(a.get("url") or "")):
                raise ValueError(f"签名服务只打开 douyin.com / iesdouyin.com 页面: {str(a.get('url') or '')[:80]}")
            if self._list_cid and self._list_cid != cid:
                raise ListBusy("另一个任务正在用页面滚动加载抖音作品，排队等待")
            br = self._browser_for(a.get("proxy") or None, a.get("cookies") or [])
            self._list_cid = cid
            self._list_last = time.monotonic()
            try:
                b = br.list_begin(str(a.get("url") or ""), str(a.get("kind") or "user"), float(a.get("timeout") or 45))
                self._note_mem(br, b)                     # v0.13: per batch
                return {"batch": b}
            except Exception:
                self._list_cid = ""
                raise
            finally:
                self._list_last = time.monotonic()
        if self.browser is None or not self._list_cid:
            raise RuntimeError("页面滚动列表尚未开始（请先调用 list_begin）")
        if self._list_cid != cid:
            raise RuntimeError("浏览器正被另一个任务用于页面滚动列表")
        if op == "list_next":
            try:
                b = self.browser.list_next()
                self._note_mem(self.browser, b)
                return {"batch": b}
            except Exception:
                self._list_cid = ""
                try:
                    self.browser.list_end()
                except Exception:  # noqa: BLE001
                    pass
                raise
            finally:
                self._list_last = time.monotonic()
        self._list_cid = ""
        self._note_mem(self.browser, final=True)          # v0.13: the end of the scroll session
        self.browser.list_end()
        return {"ended": True}

    def _browser_for(self, proxy: Optional[str], cookies: list[dict]):
        self.released = False
        self._profile_args = (proxy, list(cookies or []))
        key = _profile_key(proxy, cookies)
        if self.browser is not None and key != self.profile:
            self._log("代理 / cookies 与当前浏览器不同，重新创建浏览器内核")
            try:
                self.browser.close()
            except Exception:  # noqa: BLE001
                pass
            self.browser = None
            self._list_cid = ""
        if self.browser is None:
            jar = [_Cookie(c) for c in cookies] if cookies else None
            self.browser = self.factory(proxy, jar, self._log)
            self.profile = key
        return self.browser


# ====================================================================== service process entry
def rotate_log(path: Path, keep: int = LOG_KEEP) -> None:
    """``path`` -> ``path.1`` -> ``path.2`` …, at most ``keep`` files in all (v0.12: a start no longer empties the log
    of the run before - that is the one that tells why it ended).  A file another process holds open stays."""
    for i in range(keep - 1, 0, -1):
        src = path.with_name(f"{path.name}.{i - 1}" if i > 1 else path.name)
        dst = path.with_name(f"{path.name}.{i}")
        try:
            if src.exists():
                os.replace(src, dst)
        except OSError:
            pass


def _service_log():
    path = _log_file()
    rotate_log(path)
    state = {"f": None, "n": 0}

    def open_log(mode: str) -> None:
        try:
            state["f"] = open(path, mode, encoding="utf-8", buffering=1)
            state["n"] = path.stat().st_size if mode == "a" else 0
        except OSError:
            state["f"] = None

    open_log("a")

    def log(m: str) -> None:
        line = time.strftime("%Y-%m-%d %H:%M:%S ") + str(m) + "\n"
        f = state["f"]
        if f is None:
            return
        try:
            f.write(line)
            state["n"] += len(line.encode("utf-8"))
            if state["n"] > LOG_CAP:            # a very long run: start over, the full one becomes .1
                f.close()
                rotate_log(path)
                open_log("w")
        except (OSError, ValueError):
            pass

    def close() -> None:
        f, state["f"] = state["f"], None
        if f is not None:
            try:
                f.close()
            except OSError:
                pass

    log.close = close                           # (the process exit closes it too)
    return log


def _service_command() -> tuple[list[str], Optional[str]]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--dy-service"], None
    root = str(Path(__file__).resolve().parents[2])
    return [sys.executable, "-m", "cozone", "--dy-service"], root


def _spawn_detached() -> None:
    """Start the real service with no console, no inherited stdio and no parent link
    (so ``taskkill /T`` on a worker never reaches it)."""
    cmd, cwd = _service_command()
    flags = 0
    if os.name == "nt":
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)


def service_main(argv: list[str]) -> int:
    """``--dy-service [--spawn]`` entry point (called from ``cozone.__main__``)."""
    if "--spawn" in argv:
        if live_state():
            return 0
        _spawn_detached()
        return 0
    if live_state():
        return 0  # single instance: another service is already answering
    if not browser_available():
        return 3
    log = _service_log()
    svc = DyService(log=log)
    try:
        svc.start()
        time.sleep(0.3)
        st = read_state()
        if not st or int(st.get("pid") or 0) != svc.pid:
            log("检测到另一个签名服务实例，本进程退出")
            svc.stop("duplicate")
            svc._cleanup()
            return 0
        svc.serve_forever()
    except Exception as e:  # noqa: BLE001
        log(f"签名服务异常退出: {type(e).__name__}: {e}")
        svc._cleanup()
        return 1
    return 0


# ====================================================================== client
def _acquire_lock(stale: float = 60.0) -> bool:
    lf = _lock_file()
    try:
        if lf.exists() and time.time() - lf.stat().st_mtime > stale:
            lf.unlink()
    except OSError:
        pass
    try:
        fd = os.open(str(lf), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    except OSError:
        return True  # cannot lock at all: just go ahead
    try:
        os.write(fd, str(os.getpid()).encode())
    finally:
        os.close(fd)
    return True


def _release_lock() -> None:
    try:
        _lock_file().unlink()
    except OSError:
        pass


def ensure_service(log=None, timeout: float = SPAWN_TIMEOUT) -> dict:
    """Return a live service state ``{port, token, ...}``, spawning the service when
    needed. Raises RuntimeError when none could be reached in ``timeout`` seconds."""
    log = log or (lambda m: None)
    st = live_state()
    if st:
        return st
    deadline = time.monotonic() + timeout
    owner = _acquire_lock()
    try:
        if owner:
            st = live_state()  # somebody may have started it while we were taking the lock
            if st:
                return st
            log("启动共享的抖音签名服务（内置浏览器内核，仅首次任务需要等待）…")
            cmd, cwd = _service_command()
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            try:
                p = subprocess.Popen(cmd + ["--spawn"], cwd=cwd, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
                p.wait(timeout=30)
            except (OSError, subprocess.TimeoutExpired) as e:
                raise RuntimeError(f"无法启动抖音签名服务: {e}") from e
        else:
            log("等待另一个任务启动的抖音签名服务…")
        while time.monotonic() < deadline:
            st = live_state()
            if st:
                return st
            time.sleep(0.25)
        raise RuntimeError("等待抖音签名服务启动超时")
    finally:
        if owner:
            _release_lock()


class DyServiceClient:
    """``DyBrowser``-compatible proxy that talks to the shared service."""

    api_timeout = 30.0

    def __init__(self, state: dict, proxy: Optional[str] = None, cookiejar=None, log=None):
        self._log = log or (lambda m: None)
        self._port, self._token = int(state["port"]), str(state["token"])
        self.proxy = proxy or None
        self._cookies = _cookie_list(cookiejar)
        self.profile = _profile_key(self.proxy, self._cookies)
        self.has_login_cookie = any(c["name"] in LOGIN_COOKIES for c in self._cookies)
        self.ready_url = ""
        self.env: dict = {}
        self.last_mem: dict = {}          # v0.13: the service's reading after the last signed request
        self._sock: Optional[socket.socket] = None
        self.service_pid = 0
        self._cid = secrets.token_hex(6)  # identifies this client's page-driven listing session
        self._connect()
        info = self._call("ping", {}, PING_TIMEOUT)
        self.service_pid = int(info.get("pid") or 0)
        if info.get("profile") == self.profile:
            self.ready_url = info.get("ready_url") or ""
            self.has_login_cookie = self.has_login_cookie or bool(info.get("has_login_cookie"))

    # ------------------------------------------------------------ transport
    def _connect(self) -> None:
        self.close()
        self._sock = socket.create_connection((HOST, self._port), timeout=PING_TIMEOUT)

    def _call(self, op: str, args: dict, timeout: float, _retry: bool = True):
        req = {"token": self._token, "op": op, "args": args}
        try:
            if self._sock is None:
                self._connect()
            r = _send_request(self._sock, req, timeout)
            if not r.get("ok") and r.get("etype") == "ServiceExiting":
                raise ConnectionError(r.get("error") or "服务正在退出")
        except (OSError, ValueError) as e:
            if _retry and op != "shutdown":
                # the service may have gone away (idle exit); start / find it again once
                self._log(f"与抖音签名服务的连接中断（{type(e).__name__}），重新连接…")
                st = ensure_service(self._log)
                self._port, self._token = int(st["port"]), str(st["token"])
                self._connect()
                if op == "get_json" and self.ready_url:
                    self._call("open", {"url": self.ready_url, "proxy": self.proxy, "cookies": self._cookies},
                               OP_TIMEOUT, _retry=False)
                return self._call(op, args, timeout, _retry=False)
            raise RuntimeError(f"抖音签名服务通信失败: {e}") from e
        if r.get("ok"):
            return r.get("result")
        msg = r.get("error") or "未知错误"
        if r.get("etype") == "BrowserUnavailable":
            raise BrowserUnavailable(msg)
        if r.get("etype") == "CaptchaRequired":
            raise CaptchaRequired(msg)
        if r.get("etype") == "BrowserCrashed":
            raise BrowserCrashed(msg)               # v0.12: the service makes a new browser for the next request
        if r.get("etype") == "ProfileChanged":
            raise ProfileChanged(msg)
        if r.get("etype") == "ListBusy":
            raise ListBusy(msg)
        raise RuntimeError(msg)

    def _wait_turn(self, op: str, args: dict, timeout: float):
        """``_call`` that waits while another task's scroll session holds the browser (``ListBusy``): asks
        again every few seconds, logs once a minute, gives up after ``LIST_WAIT_MAX`` seconds."""
        t0 = time.monotonic()
        noted = None
        while True:
            try:
                return self._call(op, args, timeout)
            except ListBusy as e:
                waited = time.monotonic() - t0
                if waited >= LIST_WAIT_MAX:
                    mins = f"{LIST_WAIT_MAX / 60:.0f}"
                    raise RuntimeError(f"等待另一个任务的抖音页面滚动超过 {mins} 分钟（{e}）") from None
                if noted is None or waited - noted >= LIST_WAIT_NOTE:
                    noted = waited
                    self._log("另一个任务正在用页面滚动加载抖音作品，排队等待（同一时间只滚动一个页面）"
                              + (f"，已等待 {waited / 60:.0f} 分钟" if waited >= 60 else "") + "…")
                time.sleep(min(LIST_WAIT_POLL + random.uniform(0, 1.0), max(0.05, LIST_WAIT_MAX - waited)))

    # ------------------------------------------------------------ DyBrowser surface
    def wait(self, ms: int) -> None:
        time.sleep(max(0, ms) / 1000.0)

    def open(self, url: str, timeout: float = 45) -> dict:
        res = self._wait_turn("open", {"url": url, "proxy": self.proxy, "cookies": self._cookies,
                                       "timeout": timeout}, max(OP_TIMEOUT, timeout + 30))
        self.env = res.get("env") or {}
        self.ready_url = url  # the service may serve it from another warm douyin.com page
        self.has_login_cookie = self.has_login_cookie or bool(res.get("has_login_cookie"))
        return self.env

    def get_json(self, path: str, params: dict, timeout: float = 0, retries: int = 3) -> Optional[dict]:
        timeout = timeout or self.api_timeout
        args = {"path": path, "params": params, "timeout": timeout, "retries": retries, "profile": self.profile}
        try:
            res = self._call("get_json", args, max(OP_TIMEOUT, timeout * retries + 30))
        except ProfileChanged:
            # another task switched the shared browser to its cookies: switch back to ours, then sign
            self._log("签名浏览器刚被另一个任务（另一组 cookies / 代理）使用，切换回本任务的登录状态…")
            self.open(self.ready_url or "https://www.douyin.com/")
            res = self._call("get_json", args, max(OP_TIMEOUT, timeout * retries + 30))
        mem = (res or {}).get("mem")
        self.last_mem = dict(mem) if isinstance(mem, dict) else {}
        return (res or {}).get("data")

    # page-driven listing (see DyBrowser.list_begin / list_next / list_end)
    def list_begin(self, url: str, kind: str = "user", timeout: float = 45) -> dict:
        res = self._wait_turn("list_begin", {"cid": self._cid, "url": url, "kind": kind, "timeout": timeout,
                                             "proxy": self.proxy, "cookies": self._cookies},
                              max(OP_TIMEOUT, (timeout + 20) * 4))
        self.ready_url = url
        return (res or {}).get("batch") or {}

    def list_next(self) -> dict:
        res = self._call("list_next", {"cid": self._cid}, OP_TIMEOUT, _retry=False)
        return (res or {}).get("batch") or {}

    def list_end(self) -> None:
        try:
            self._call("list_end", {"cid": self._cid}, PING_TIMEOUT * 4, _retry=False)
        except RuntimeError:
            pass

    def close(self) -> None:
        """Close this connection only; the browser stays alive in the service."""
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


def service_enabled() -> bool:
    return os.environ.get("OG_DY_SERVICE", "1").strip().lower() not in ("0", "false", "no", "off")


def connect_browser(proxy: Optional[str] = None, cookiejar=None, log=None):
    """Browser-like signer for the engine: the shared service when possible, else an
    in-process ``DyBrowser``. Raises ``BrowserUnavailable`` in the lite build."""
    log = log or (lambda m: None)
    if not browser_available():
        raise BrowserUnavailable("缺少 QtWebEngine 组件 (PySide6-WebEngine)")
    if service_enabled():
        try:
            st = ensure_service(log)
            return DyServiceClient(st, proxy=proxy, cookiejar=cookiejar, log=log)
        except Exception as e:  # noqa: BLE001
            log(f"无法使用共享的抖音签名服务（{e}），改用本任务内置的浏览器内核")
    from .dy_sign import DyBrowser

    return DyBrowser(ua=None, proxy=proxy, cookiejar=cookiejar, log=log)


def stop_service(timeout: float = 5.0, wait: float = 3.0) -> bool:
    """Ask a running service to exit (the GUI calls this at exit) and wait up to
    ``wait`` seconds for it to remove its state file. Returns True when a service
    was told to stop. The state file is only removed here when the service confirmed
    the shutdown or its process is gone: a busy service that merely did not answer in
    time keeps its file (otherwise it would turn into an orphan Chromium)."""
    st = read_state()
    if not st:
        return False
    confirmed = False
    try:
        with socket.create_connection((HOST, int(st["port"])), timeout=timeout) as s:
            r = _send_request(s, {"token": st["token"], "op": "shutdown", "args": {}}, timeout)
        confirmed = bool(r.get("ok"))
    except (OSError, ValueError):
        r = {}
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and state_file().exists():
        time.sleep(0.05)
    if state_file().exists() and (confirmed or not pid_alive(int(st.get("pid") or 0))):
        try:
            state_file().unlink()
        except OSError:
            pass
    return confirmed
