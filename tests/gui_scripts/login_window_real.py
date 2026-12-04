"""The real login window (gui/login_dialog.WebLoginBrowser, QtWebEngine) against a fake 小红书 site on 127.0.0.1.

Run by tests/test_login_window_real.py in a child process (QtWebEngine never loads into pytest); also works
standalone.  No network, no account: the fake site hands out its cookies with Set-Cookie (an HttpOnly session
cookie, an expiring one, an HttpOnly one with Expires) and its page state / ``user/me`` answer says visitor or
logged in.  Prints one JSON line (``RESULT {...}``) with what happened, then the marker.

Steps: a fresh profile starts from the existing export (seeded); a visitor page never overwrites the export; the
logged-in page shows 「已登录：<昵称>」 and is exported atomically with every cookie + the meta; a visitor again
keeps that export, and so does a page that does not say who is logged in (小红书 visitors hold a web_session too);
the 「处理验证」 window refuses on a captcha page and continues on the logged-in one; a second platform's window has
its own profile; 退出登录 of 小红书 forgets only 小红书's browser session; without a saved login an unconfirmed state
is saved (未确认).
"""
from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import _env

_env.setup("og_login_real_")

from cozone.engines.dy_sign import qt_env_defaults  # noqa: E402

qt_env_defaults()
import PySide6.QtWebEngineWidgets  # noqa: E402,F401  (must precede QApplication)
from PySide6.QtCore import QCoreApplication, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
app = QApplication(sys.argv)

from cozone.core import cookies as CK  # noqa: E402
from cozone.core import login_guard  # noqa: E402
from cozone.core.settings import login_cookie_file  # noqa: E402
from cozone.gui import login_dialog as ld  # noqa: E402

step = _env.step
NICK = "本地小号"
FUTURE = "Wed, 01 Jan 2031 00:00:00 GMT"
seen: list[dict] = []          # what the site received: path + the cookies the browser sent

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>%(title)s</title></head><body>
<div id="app">%(body)s</div>
<script>window.__INITIAL_STATE__=%(state)s</script>
<script>var me = new XMLHttpRequest(); me.open('GET', '/api/sns/web/v2/user/me'); me.send();</script>
</body></html>"""


class Site(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, status, body, ctype="text/html; charset=utf-8", cookies=()):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for c in cookies:
            self.send_header("Set-Cookie", c)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802 (http.server API)
        u = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        cookie = self.headers.get("Cookie") or ""
        seen.append({"path": u.path, "query": u.query, "cookie": cookie})
        logged = "web_session=sess-login" in cookie
        if u.path == "/explore":
            mode = q.get("mode", "guest")
            if mode == "login":
                sets = ["web_session=sess-login; Path=/; HttpOnly", "a1=dev-a1; Path=/; Max-Age=86400",
                        f"id_token=tok-123; Path=/; HttpOnly; Expires={FUTURE}"]
                state = {"user": {"loggedIn": True, "userInfo": {"nickname": NICK}}}
            else:
                sets = ["web_session=sess-guest; Path=/; HttpOnly"]
                state = {"user": {"loggedIn": False, "userInfo": {}}}
            return self._send(200, PAGE % {"title": "本地 小红书", "body": mode, "state": json.dumps(state)},
                              cookies=sets)
        if u.path == "/api/sns/web/v2/user/me":
            data = {"guest": False, "nickname": NICK} if logged else {"guest": True, "nickname": ""}
            return self._send(200, json.dumps({"code": 0, "success": True, "data": data}),
                              "application/json; charset=utf-8")
        if u.path.startswith("/website-login/captcha"):
            return self._send(200, PAGE % {"title": "安全验证", "body": "captcha", "state": "{}"})
        if u.path == "/x-login":
            return self._send(200, "<html><body>x</body></html>", cookies=["auth_token=xtok; Path=/; HttpOnly"])
        if u.path == "/echo":
            return self._send(200, "<html><body>echo</body></html>")
        self._send(404, "nope")


srv = ThreadingHTTPServer(("127.0.0.1", 0), Site)
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_address[1]}"
LOCAL = ("127.0.0.1",)

messages: list[tuple[str, str]] = []
ld.QMessageBox.information = lambda parent, title, text: messages.append(("info", title))
ld.QMessageBox.warning = lambda parent, title, text: messages.append(("warning", title))
writes: list[str] = []
_real_write = ld.atomic_write_text


def _write(path, text):
    writes.append(str(path))
    _real_write(path, text)


ld.atomic_write_text = _write


def pump(cond, timeout=25.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    app.processEvents()
    return cond()


def window(platform: str, url: str, verify: bool = False) -> "ld.WebLoginBrowser":
    d = ld.WebLoginBrowser(platform, None, url=url, verify=verify, cookie_domains=LOCAL)
    d.setAttribute(Qt.WA_DontShowOnScreen, True)
    d.show()
    assert pump(lambda: d.loaded), f"page did not load: {url}"
    return d


def goto(d, url: str) -> None:
    d.loaded = False
    d.view.load(ld.QUrl(url))
    assert pump(lambda: d.loaded), f"page did not load: {url}"


def settle(d, want_state: str) -> str:
    """Probe until the window's account state is ``want_state`` (the page's own user/me answer arrives late)."""
    pump(lambda: (d.refresh_account(1.0) or True) and d.decide()[0] == want_state, 15)
    return d.decide()[0]


def sent_to(path_query: str) -> str:
    return next((s["cookie"] for s in reversed(seen) if f"{s['path']}?{s['query']}" == path_query), "?")


out: dict = {}
xf = login_cookie_file("xiaohongshu")
OLD = "# Netscape HTTP Cookie File\n.xiaohongshu.com\tTRUE\t/\tTRUE\t0\tweb_session\told-login\n"
xf.write_text(OLD, "utf-8")
login_guard.hold("xiaohongshu", "测试：需要人工验证")

# 1. a fresh profile starts from the existing export; a visitor page never overwrites it
d = window("xiaohongshu", f"{BASE}/explore?mode=guest")
out["seeded"] = any(c.name().data() == b"web_session" and c.domain() == ".xiaohongshu.com"
                    and c.value().data() == b"old-login" for c in d.cookies.values())
out["guest_state"] = settle(d, "guest")
out["guest_label"] = d.account_label.text()
out["guest_has_session"] = d.has_session()                 # 小红书 gives visitors a web_session too
out["guest_save"] = d._save()
out["export_after_guest"] = xf.read_text("utf-8") == OLD
out["guest_meta"] = CK.read_login_meta("xiaohongshu")
out["still_held_after_guest"] = login_guard.held("xiaohongshu") is not None
step(f"visitor: {out['guest_label']} / save={out['guest_save']}")

# 2. log in: 「已登录：<昵称>」, exported atomically with every cookie, meta written, hold lifted
goto(d, f"{BASE}/explore?mode=login")
out["login_state"] = settle(d, "logged_in")
out["login_label"] = d.account_label.text()
writes.clear()
out["login_save"] = d._save()
text = xf.read_text("utf-8")
rows = {ln.split("\t")[5]: ln.split("\t") for ln in text.splitlines() if ln and not ln.startswith("#")}
now = time.time()
out["export"] = {name: {"domain": r[0], "expiry": int(r[4]), "value": r[6]} for name, r in rows.items()}
out["session_cookie_expiry_zero"] = rows.get("web_session", [""] * 7)[4] == "0"
out["a1_expires_later"] = int(rows.get("a1", ["0"] * 7)[4]) > now + 3600
out["id_token_expires_2031"] = int(rows.get("id_token", ["0"] * 7)[4]) > now + 365 * 86400
out["atomic"] = writes == [str(xf)] and not list(xf.parent.glob("*.tmp"))
out["meta"] = {k: v for k, v in CK.read_login_meta("xiaohongshu").items() if k != "saved_at"}
out["held_after_login"] = login_guard.held("xiaohongshu") is not None
out["dialog_result"] = d.result
step(f"login: {out['login_label']} / save={out['login_save']}")
d.close()
d.deleteLater()

# 3. a visitor again (the site replaces web_session): the working export stays
d = window("xiaohongshu", f"{BASE}/explore?mode=guest")
out["guest2_state"] = settle(d, "guest")
out["guest2_save"] = d._save()
out["export_kept"] = "sess-login" in xf.read_text("utf-8") and "sess-guest" not in xf.read_text("utf-8")
# 3b. a page that does not say who is logged in (no page state, no user/me) with the visitor's web_session: an
#     unconfirmed state never replaces the saved login either
goto(d, f"{BASE}/echo?who=unknown")
out["unknown_state"] = settle(d, "unknown")
out["unknown_label"] = d.account_label.text()
out["unknown_save"] = d._save()
out["export_kept_unknown"] = "sess-login" in xf.read_text("utf-8") and "sess-guest" not in xf.read_text("utf-8")
d.close()
d.deleteLater()

# 4. 「处理验证」: refused on the captcha page, allowed once the page is a logged-in one again
v = window("xiaohongshu", f"{BASE}/website-login/captcha?verifyBiz=461", verify=True)
pump(lambda: (v.refresh_account(1.0) or True) and "验证" in v.account_label.text(), 10)
out["verify_on_captcha"] = {"enabled": v.save_btn.isEnabled(), "label": v.account_label.text()}
out["verify_save_on_captcha"] = v._save()
goto(v, f"{BASE}/explore?mode=login")
settle(v, "logged_in")
pump(lambda: (v._show_state() or True) and v.save_btn.isEnabled(), 10)
out["verify_after"] = {"enabled": v.save_btn.isEnabled(), "label": v.account_label.text()}
out["verify_save_after"] = v._save()
v.close()
v.deleteLater()

# 5. a second platform has its own profile; 退出登录 of 小红书 forgets only 小红书's session
x = window("x", f"{BASE}/x-login")
out["x_save"] = x._save()
goto(x, f"{BASE}/echo?who=x-before")
d = window("xiaohongshu", f"{BASE}/echo?who=xhs-before")
out["before"] = {"xhs": sent_to("/echo?who=xhs-before"), "x": sent_to("/echo?who=x-before")}
ld.logout("xiaohongshu")
goto(d, f"{BASE}/echo?who=xhs-after")
goto(x, f"{BASE}/echo?who=x-after")
out["after"] = {"xhs": sent_to("/echo?who=xhs-after"), "x": sent_to("/echo?who=x-after")}
out["files_after_logout"] = {"xhs_export": xf.exists(), "xhs_meta": ld.CK.login_meta_file("xiaohongshu").exists(),
                             "x_export": login_cookie_file("x").exists(),
                             "x_profile_dir": ld.profile_dir("x").exists()}
out["profiles"] = sorted(p.name for p in ld.profile_dir("x").parent.iterdir())
# 6. with no saved login an unconfirmed state may still be saved (marked 未确认): the way out when the page never
#    says who is logged in
goto(d, f"{BASE}/explore?mode=guest")
goto(d, f"{BASE}/echo?who=first")
settle(d, "unknown")
out["first_unknown_save"] = d._save()
out["first_unknown_confirmed"] = CK.read_login_meta("xiaohongshu").get("confirmed")
out["messages"] = messages
print("RESULT " + json.dumps(out, ensure_ascii=False), flush=True)
srv.shutdown()
_env.finish("LOGIN WINDOW REAL OK")
