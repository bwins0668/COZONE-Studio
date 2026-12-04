"""Session cookies of a cookies.txt are sent (v0.10).

The login helper (gui/login_dialog.py ``_save``) writes expiry 0 for session cookies, like many exporters.
``MozillaCookieJar`` loads 0 as "already expired" and ``requests`` never sends an expired cookie, so before
v0.10 every engine that builds its session with ``base.make_session`` silently dropped them (found while
hardening the Douyin login path).  ``base.load_cookiejar`` now turns expiry 0 into a session cookie; a real
expiry in the past still stays expired.  Offline: the Cookie header of a prepared request is inspected.
"""
from __future__ import annotations

import time

import requests

from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import base


def _file(tmp, rows) -> str:
    lines = ["# Netscape HTTP Cookie File", "# Saved by OmniGrab login helper", ""]
    for dom, name, exp, value in rows:
        sub = "TRUE" if dom.startswith(".") else "FALSE"
        lines.append("\t".join([dom, sub, "/", "TRUE", str(int(exp)), name, value]))
    p = tmp / "cookies.txt"
    p.write_text("\n".join(lines) + "\n", "utf-8")
    return str(p)


def _sent(session, url: str) -> str:
    req = requests.Request("GET", url)
    return session.prepare_request(req).headers.get("Cookie", "")


def test_session_cookies_of_a_cookies_file_are_sent(og_tmp):
    f = _file(og_tmp, [(".rednote.com", "web_session", 0, "sess"),
                       (".rednote.com", "a1", time.time() + 86400 * 300, "dev"),
                       (".rednote.com", "old", time.time() - 86400, "gone"),
                       ("www.douyin.com", "sessionid", 0, "dy")])
    spec = TaskSpec(url="u", platform="xiaohongshu", kind="profile", out_dir=str(og_tmp), cookies={"file": f},
                    options=TaskOptions())
    jar = base.load_cookiejar(spec)
    by = {c.name: c for c in jar}
    assert by["web_session"].expires is None and by["web_session"].discard
    assert by["a1"].expires and by["old"].expires                      # real expiries are kept as they are
    s = base.make_session(spec)
    sent = _sent(s, "https://www.rednote.com/user/profile/x")
    assert "web_session=sess" in sent and "a1=dev" in sent and "old=" not in sent
    assert "sessionid=dy" in _sent(s, "https://www.douyin.com/") and "web_session" not in _sent(
        s, "https://www.xiaohongshu.com/")
