"""Structured errors end-to-end (offline): ``classify_message`` keyword rules, the worker's
exception -> ``error`` event mapping (``core/worker.error_event_for``) for every ``EngineError``
subclass, the legacy ``base.NeedLogin`` compatibility and the ``done.incomplete`` flag.
v0.11: ``NEED_VERIFY`` / ``NeedVerifyError`` - explicit only (never from message text), ``need_verify: true`` in
the event with ``need_login`` false, exported as ``engines.common.NeedVerify``.
v0.12 (C3 / C4): ``LOCAL`` - ``is_disk_full`` / ``is_network_down`` (errno / winerror and local texts only, also
through ``__cause__`` / ``__context__`` / args; never an HTTP status, a refused / reset connection or a time-out),
``classify_message`` checks them first, ``refine_kind``, ``LocalError`` / ``DiskFullError`` / ``NetworkDownError``,
the ``"local"`` field of the error event, a ``file`` failure with ``local=True`` that is no failed file of the
listing, ``as_engine_error`` / ``listing_interrupted`` in engines/common.py and the real worker loop."""
from __future__ import annotations

import io
import json
import socket
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cozone.core import errors as E  # noqa: E402
from cozone.core.events import PREFIX, Emitter, parse_line  # noqa: E402
from cozone.core.worker import error_event_for  # noqa: E402
from cozone.engines import NeedLogin, base, common  # noqa: E402


# ---------------------------------------------------------------- classify_message
@pytest.mark.parametrize("msg, kind", [
    ("该内容需要登录后才能下载", E.ErrorKind.NEED_LOGIN),
    ("login required", E.ErrorKind.NEED_LOGIN),
    ("HTTP 429 请求过于频繁", E.ErrorKind.RATE_LIMITED),
    ("Too Many Requests", E.ErrorKind.RATE_LIMITED),
    ("B站风控拦截了投稿列表请求（HTTP 412）", E.ErrorKind.RATE_LIMITED),
    ("抖音接口请求失败: 空响应（风控）", E.ErrorKind.RATE_LIMITED),
    ("抖音的主页需要浏览器内核签名，而当前为精简版", E.ErrorKind.UNSUPPORTED),
    ("视频不存在或已被删除", E.ErrorKind.PERMANENT),
    ("找不到微博用户: abc", E.ErrorKind.PERMANENT),
    ("HTTP Error 404: Not Found", E.ErrorKind.PERMANENT),
    ("ConnectionError: Read timed out", E.ErrorKind.TRANSIENT),
    ("", E.ErrorKind.TRANSIENT),
])
def test_classify_message_rules(msg, kind):
    assert E.classify_message(msg) is kind


def test_classify_429_needs_word_boundary():
    # a "429" inside an URL path / id must not count as a rate limit
    assert E.classify_message("无法获取 https://x.com/i/status/4291234567") is not E.ErrorKind.RATE_LIMITED
    assert E.classify_message("HTTP 429") is E.ErrorKind.RATE_LIMITED


def test_need_login_wins_over_rate_limit_keywords():
    assert E.classify_message("请求过于频繁，请登录后重试") is E.ErrorKind.NEED_LOGIN


def test_kind_from_event_prefers_explicit_kind():
    assert E.kind_from_event({"msg": "不存在", "kind": "rate_limited"}) is E.ErrorKind.RATE_LIMITED
    assert E.kind_from_event({"msg": "不存在", "kind": "bogus"}) is E.ErrorKind.PERMANENT
    assert E.kind_from_event({"msg": "timeout"}) is E.ErrorKind.TRANSIENT


# ---------------------------------------------------------------- worker mapping
@pytest.mark.parametrize("exc, kind, need_login", [
    (E.PermanentError("视频不存在"), "permanent", False),
    (E.TransientError("网络错误"), "transient", False),
    (E.RateLimitedError("HTTP 429"), "rate_limited", False),
    (E.NeedLoginError("需要登录"), "need_login", True),
    (E.NeedVerifyError("小红书要求滑块验证"), "need_verify", False),
    (E.NeedVerifyError(), "need_verify", False),
    (E.UnsupportedError("精简版"), "unsupported", False),
    (E.IncompleteError("列表未完整"), "incomplete", False),
    (E.EngineError("plain", E.ErrorKind.PERMANENT), "permanent", False),
    (NeedLogin("engines.NeedLogin"), "need_login", True),
    (base.NeedLogin("legacy base.NeedLogin"), "need_login", True),
    (KeyboardInterrupt(), "transient", False),
    (RuntimeError("视频不存在或已被删除"), "permanent", False),           # keyword fallback
    (RuntimeError("HTTP 429 Too Many Requests"), "rate_limited", False),
    (ValueError("无法识别的链接"), "permanent", False),
    (OSError("Read timed out"), "transient", False),
])
def test_error_event_for(exc, kind, need_login):
    ev = error_event_for(exc)
    assert ev["kind"] == kind
    assert ev["need_login"] is need_login
    assert ev["msg"]


def test_error_event_need_verify_flag_only_for_need_verify():
    ev = error_event_for(E.NeedVerifyError())
    assert (ev["kind"], ev["need_verify"], ev["need_login"]) == ("need_verify", True, False)
    assert ev["msg"] == E.NEED_VERIFY_MSG, "default Chinese message"
    assert error_event_for(E.NeedVerifyError("抖音要求滑块验证"))["msg"] == "抖音要求滑块验证"
    assert error_event_for(E.EngineError("", E.ErrorKind.NEED_VERIFY))["msg"] == E.NEED_VERIFY_MSG
    for exc in (E.NeedLoginError("x"), base.NeedLogin("x"), E.RateLimitedError("x"), RuntimeError("请完成滑块验证"),
                KeyboardInterrupt()):
        assert error_event_for(exc)["need_verify"] is False, exc


def test_need_verify_is_never_inferred_from_text():
    for msg in ("需要验证", "请完成安全验证", "滑块验证", "captcha required", "verify", "461 验证码", "登录被拒"):
        assert E.classify_message(msg) is not E.ErrorKind.NEED_VERIFY, msg
        assert E.kind_from_event({"msg": msg}) is not E.ErrorKind.NEED_VERIFY, msg
    assert E.kind_from_event({"msg": "x", "kind": "need_verify"}) is E.ErrorKind.NEED_VERIFY
    assert E.kind_from_event({"msg": "x", "need_verify": True}) is E.ErrorKind.NEED_VERIFY, "the flag, not the text"
    assert E.kind_from_event({"msg": "x", "kind": "rate_limited", "need_verify": True}) is E.ErrorKind.RATE_LIMITED


def test_need_verify_error_is_an_engine_error_but_no_need_login():
    e = E.NeedVerifyError()
    assert isinstance(e, E.EngineError) and e.kind is E.ErrorKind.NEED_VERIFY and str(e) == E.NEED_VERIFY_MSG
    assert not isinstance(e, E.NeedLoginError) and not isinstance(e, base.NeedLogin), "except NeedLogin must miss it"
    assert common.NeedVerify is E.NeedVerifyError
    from cozone import engines

    assert engines.NeedVerify is E.NeedVerifyError
    # per-item fault tolerance never swallows it: it concerns the whole run
    em = Emitter(io.StringIO())
    with pytest.raises(E.NeedVerifyError):
        with common.guard(em, "post1"):
            raise E.NeedVerifyError("滑块")
    assert E.ErrorKind("need_verify") is E.ErrorKind.NEED_VERIFY


def test_error_event_message_for_plain_exception_carries_type():
    ev = error_event_for(KeyError("x"))
    assert ev["msg"].startswith("KeyError")


def test_engines_need_login_is_both_new_and_legacy():
    e = NeedLogin("x")
    assert isinstance(e, E.NeedLoginError) and isinstance(e, base.NeedLogin)
    assert e.kind is E.ErrorKind.NEED_LOGIN
    assert common.NeedLogin is NeedLogin


# ---------------------------------------------------------------- emitter protocol
def _events(buf: io.StringIO) -> list[dict]:
    return [parse_line(line) for line in buf.getvalue().splitlines() if line.startswith(PREFIX)]


def test_emitter_error_event_carries_kind_and_need_login():
    buf = io.StringIO()
    em = Emitter(buf)
    em.error("a", kind="rate_limited")
    em.error("b", need_login=True)                 # old call style
    em.error("c", kind=E.ErrorKind.NEED_LOGIN)     # enum accepted
    em.error("d")
    evs = _events(buf)
    assert [(e["kind"], e["need_login"]) for e in evs] == [
        ("rate_limited", False), ("need_login", True), ("need_login", True), (None, False)]
    assert all(e["need_verify"] is False for e in evs)


def test_emitter_error_event_carries_need_verify():
    buf = io.StringIO()
    em = Emitter(buf)
    em.error("a", kind="need_verify")
    em.error("b", kind=E.ErrorKind.NEED_VERIFY)
    em.error("c", need_verify=True)                         # flag only -> kind follows
    em.error("d", need_login=True, need_verify=True)        # both, no kind: the verification wins
    em.error(**error_event_for(E.NeedVerifyError("x")))     # what the worker sends
    evs = _events(buf)
    assert [(e["kind"], e["need_login"], e["need_verify"]) for e in evs] == [
        ("need_verify", False, True), ("need_verify", False, True), ("need_verify", False, True),
        ("need_verify", True, True), ("need_verify", False, True)]


def test_emitter_done_incomplete_flag():
    buf = io.StringIO()
    em = Emitter(buf)
    em.done()
    em.mark_incomplete("429")
    em.done()
    em2 = Emitter(buf)
    em2.done(incomplete=True)
    flags = [e["incomplete"] for e in _events(buf) if e["t"] == "done"]
    assert flags == [False, True, True]
    assert em.incomplete_reason == "429"


def test_run_worker_maps_engine_error_and_incomplete(monkeypatch):
    """The real worker loop: an engine raising RateLimitedError -> error.kind; an engine that
    marks the listing incomplete -> done.incomplete without an error event."""
    from cozone.core import worker
    from cozone.core.models import TaskOptions, TaskSpec

    class Boom:
        def run(self, spec, em):
            raise E.RateLimitedError("HTTP 429")

    class Partial:
        def run(self, spec, em):
            em.file("ok", "x.jpg")
            em.mark_incomplete("list cut")

    import cozone.engines as eng

    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    spec = TaskSpec(url="https://weibo.com/u/123", platform="weibo", kind="profile", out_dir=".",
                    options=TaskOptions())

    monkeypatch.setattr(eng, "get_engine", lambda p: Boom())
    buf = io.StringIO()
    worker.run_worker(spec, Emitter(buf))
    evs = _events(buf)
    err = [e for e in evs if e["t"] == "error"]
    assert err and err[0]["kind"] == "rate_limited" and err[0]["need_login"] is False
    assert evs[-1]["t"] == "done" and evs[-1]["incomplete"] is False

    monkeypatch.setattr(eng, "get_engine", lambda p: Partial())
    buf = io.StringIO()
    worker.run_worker(TaskSpec(url="https://weibo.com/u/123", platform="weibo", kind="profile", out_dir="."),
                      Emitter(buf))
    evs = _events(buf)
    assert not [e for e in evs if e["t"] == "error"]
    assert evs[-1] == {"t": "done", "ok": 1, "skip": 0, "fail": 0, "incomplete": True}


def test_run_worker_reports_need_verify(monkeypatch):
    """An engine raising NeedVerifyError after a file: one error event (need_verify) and done."""
    from cozone.core import worker
    from cozone.core.models import TaskSpec

    class Verify:
        def run(self, spec, em):
            em.file("ok", "a.jpg")
            raise common.NeedVerify("小红书要求人工验证（461）")

    import cozone.engines as eng

    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    monkeypatch.setattr(eng, "get_engine", lambda p: Verify())
    buf = io.StringIO()
    worker.run_worker(TaskSpec(url="https://www.xiaohongshu.com/user/profile/5f3c1a2b0000000001001234",
                               platform="xiaohongshu", kind="profile", out_dir="."), Emitter(buf))
    evs = _events(buf)
    err = [e for e in evs if e["t"] == "error"]
    assert len(err) == 1
    assert (err[0]["kind"], err[0]["need_verify"], err[0]["need_login"]) == ("need_verify", True, False)
    assert err[0]["msg"] == "小红书要求人工验证（461）"
    # v0.11 G1: a profile listing that an exception ended after files were reported is incomplete
    assert evs[-1] == {"t": "done", "ok": 1, "skip": 0, "fail": 0, "incomplete": True}
    tracebacks = [e for e in evs if e["t"] == "log" and "Traceback" in e.get("msg", "")]
    assert tracebacks == [], "an EngineError logs no traceback"


def test_run_worker_unknown_link_is_permanent():
    from cozone.core import worker
    from cozone.core.models import TaskSpec

    buf = io.StringIO()
    worker.run_worker(TaskSpec(url="https://example.com/nothing", platform="unknown", kind="unknown", out_dir="."),
                      Emitter(buf))
    err = [e for e in _events(buf) if e["t"] == "error"]
    assert err[0]["kind"] == "permanent"
    assert json.loads(buf.getvalue().splitlines()[-1][len(PREFIX):])["t"] == "done"


# ====================================================================== v0.12 C3: this machine's problems (LOCAL)
def _os(code: int, text: str = "x") -> OSError:
    """An OSError as Windows raises it for ``winerror`` ``code`` (Python maps the errno)."""
    return OSError(0, text, None, code)


def _caused(outer: BaseException, inner: BaseException, context: bool = False) -> BaseException:
    if context:
        outer.__context__ = inner
    else:
        outer.__cause__ = inner
    return outer


def _dns() -> OSError:
    return socket.gaierror(11001, "getaddrinfo failed")


def _wrapped(inner: BaseException) -> BaseException:
    """``requests`` style: a ConnectionError whose argument is the error it wraps."""
    import requests

    return requests.exceptions.ConnectionError(inner)


DISK_FULL = [
    "[Errno 28] No space left on device",
    "OSError: [Errno 28] No space left on device: 'D:\\dl\\a.mp4.part'",
    "ERROR: unable to write data: [Errno 28] No space left on device",            # yt-dlp
    "Error writing trailer of a.mp4: No space left on device",                     # ffmpeg
    "[WinError 112] 磁盘空间不足。",
    "[WinError 39] The disk is full.",
    "There is not enough space on the disk.",
    "sqlite3.OperationalError: database or disk is full",
    "磁盘空间不足",
    OSError(28, "No space left on device"),
    _os(112, "磁盘空间不足。"),
    _os(39, "The disk is full."),
    _caused(RuntimeError("write failed"), OSError(28, "No space left on device")),
    _caused(ValueError("x"), _os(112), context=True),
    Exception("wrapper", OSError(28, "No space left on device")),
]
NOT_DISK_FULL = [
    "HTTP Error 507: Insufficient Storage",            # the server's disk: an HTTP status
    "insufficient storage",
    "[Errno 280] something", "[Errno 2] No such file or directory", "[Errno 13] Permission denied",
    "[WinError 5] 拒绝访问。", "[WinError 1120] x", "Read timed out", "disk", "空间", "",
    OSError(2, "No such file or directory"), _os(5, "拒绝访问。"), PermissionError(13, "denied"),
    TimeoutError("timed out"), None,
]
NETWORK_DOWN = [
    "[Errno 11001] getaddrinfo failed",
    "HTTPSConnectionPool(host='api.bilibili.com', port=443): Max retries exceeded with url: /x/space (Caused by "
    "NameResolutionError(\"<urllib3.connection.HTTPSConnection object at 0x0>: Failed to resolve 'api.bilibili.com' "
    "([Errno 11001] getaddrinfo failed)\"))",
    "Failed to resolve 'weibo.com'",
    "[Errno -3] Temporary failure in name resolution",
    "[WinError 10051] 向一个无法连接的网络尝试了一个套接字操作。",
    "[WinError 10065] 套接字操作尝试一个无法连接的主机。",
    "[Errno 10051] network unreachable",
    "ProxyError('Unable to connect to proxy', ConnectionRefusedError(10061, 'refused'))",
    "Unable to connect to proxy",
    _os(10051), _os(10065), _dns(), _wrapped(_dns()),
    _caused(RuntimeError("listing failed"), _os(10065)),
]
NOT_NETWORK_DOWN = [
    "ConnectionRefusedError: [WinError 10061] 由于目标计算机积极拒绝，无法连接。",      # refused: the server
    "ConnectionResetError: [WinError 10054] 远程主机强迫关闭了一个现有的连接。",        # reset
    "[WinError 10060] 由于连接方在一段时间后没有正确答复或连接的主机没有反应，连接尝试失败。",   # time-out
    "Read timed out. (read timeout=30)", "timed out",
    "HTTPSConnectionPool(host='x.com', port=443): Max retries exceeded with url: / (Caused by NewConnectionError("
    "'<urllib3.connection.HTTPSConnection object at 0x0>: Failed to establish a new connection: [WinError 10061] x'))",
    "HTTP Error 503: Service Unavailable", "502 Bad Gateway", "网络不可用，请稍后重试",       # page text
    "SSLError: CERTIFICATE_VERIFY_FAILED", "Connection aborted.", "RemoteDisconnected", "[Errno 10050] x", "",
    _os(10061), _os(10054), _os(10060), ConnectionRefusedError(10061, "refused"), TimeoutError(10060, "x"),
    socket.timeout("timed out"), None,
]


def _id(x) -> str:
    return repr(x)[:60]


@pytest.mark.parametrize("x", DISK_FULL, ids=_id)
def test_disk_full_is_recognised(x):
    assert E.is_disk_full(x) and E.local_kind(x) == "disk"
    if isinstance(x, str):
        assert E.classify_message(x) is E.ErrorKind.LOCAL


@pytest.mark.parametrize("x", NOT_DISK_FULL, ids=_id)
def test_not_disk_full(x):
    assert not E.is_disk_full(x)


@pytest.mark.parametrize("x", NETWORK_DOWN, ids=_id)
def test_network_down_is_recognised(x):
    assert E.is_network_down(x) and E.local_kind(x) == "net"
    if isinstance(x, str):
        assert E.classify_message(x) is E.ErrorKind.LOCAL


@pytest.mark.parametrize("x", NOT_NETWORK_DOWN, ids=_id)
def test_not_network_down(x):
    assert not E.is_network_down(x) and E.local_kind(x) == ""
    if isinstance(x, str):
        assert E.classify_message(x) is not E.ErrorKind.LOCAL


def test_real_urllib3_and_requests_errors():
    import requests
    from urllib3.exceptions import NameResolutionError, NewConnectionError
    from urllib3.exceptions import ProxyError as UrllibProxyError

    nre = NameResolutionError("api.bilibili.com", None, _dns())
    assert E.is_network_down(nre) and E.is_network_down(requests.exceptions.ConnectionError(nre))
    proxy = UrllibProxyError("Unable to connect to proxy", ConnectionRefusedError(10061, "refused"))
    assert E.is_network_down(proxy) and E.is_network_down(requests.exceptions.ProxyError(proxy))
    refused = NewConnectionError(None, "Failed to establish a new connection: [WinError 10061] refused")
    assert not E.is_network_down(refused) and not E.is_network_down(requests.exceptions.ConnectionError(refused))
    assert not E.is_disk_full(nre) and not E.is_network_down(OSError(28, "No space left on device"))


def test_a_broken_exception_and_a_cycle_do_not_hang():
    class Broken(Exception):
        def __str__(self):
            raise RuntimeError("no text")

    a, b = RuntimeError("a"), RuntimeError("b")
    a.__cause__, b.__cause__ = b, a
    assert not E.is_disk_full(Broken()) and not E.is_network_down(a)
    a.__context__ = OSError(28, "No space left on device")
    assert E.is_disk_full(b), "found through the cycle"


@pytest.mark.parametrize("msg", [
    "B站风控暂时拦截了投稿列表请求（HTTPSConnectionPool: … getaddrinfo failed）",   # LOCAL first: not RATE_LIMITED
    "该内容需要登录 [Errno 28] No space left on device",                            # ... not NEED_LOGIN
    "视频不存在 Failed to resolve 'www.bilibili.com'",                              # ... not PERMANENT
])
def test_local_rules_come_first(msg):
    assert E.classify_message(msg) is E.ErrorKind.LOCAL
    assert E.kind_from_event({"msg": msg}) is E.ErrorKind.LOCAL
    assert E.kind_from_event({"msg": msg, "kind": "rate_limited"}) is E.ErrorKind.RATE_LIMITED, "explicit kind wins"
    assert E.kind_from_event({"msg": "x", "kind": "local"}) is E.ErrorKind.LOCAL
    assert E.kind_from_event({"msg": "x", "local": "root"}) is E.ErrorKind.LOCAL, "the field without a kind"
    assert E.kind_from_event({"msg": "x", "kind": "bogus", "local": "disk"}) is E.ErrorKind.LOCAL
    assert E.kind_from_event({"msg": "x", "need_verify": True, "local": "net"}) is E.ErrorKind.NEED_VERIFY
    assert E.kind_from_event({"msg": "x", "local": ""}) is E.ErrorKind.TRANSIENT


T, R, L = E.ErrorKind.TRANSIENT, E.ErrorKind.RATE_LIMITED, E.ErrorKind.LOCAL


@pytest.mark.parametrize("kind, text, want", [
    (T, "ConnectionError: [Errno 11001] getaddrinfo failed", L),
    (R, "B站风控暂时拦截了投稿列表请求（…getaddrinfo failed…）", L),
    (T, "[Errno 28] No space left on device", L),
    ("transient", "[WinError 10051] x", L),
    ("rate_limited", "Unable to connect to proxy", L),
    (T, OSError(28, "No space left on device"), L),
    (R, _wrapped(_dns()), L),
    (T, "Read timed out", T),
    (R, "HTTP 429", R),
    (T, "[WinError 10061] refused", T),
    (E.ErrorKind.PERMANENT, "getaddrinfo failed", E.ErrorKind.PERMANENT),
    (E.ErrorKind.NEED_LOGIN, "[Errno 28] No space left on device", E.ErrorKind.NEED_LOGIN),
    (E.ErrorKind.NEED_VERIFY, "getaddrinfo failed", E.ErrorKind.NEED_VERIFY),
    (E.ErrorKind.UNSUPPORTED, "getaddrinfo failed", E.ErrorKind.UNSUPPORTED),
    (E.ErrorKind.INCOMPLETE, "getaddrinfo failed", E.ErrorKind.INCOMPLETE),
    (L, "anything", L),
    (None, "getaddrinfo failed", L),                     # no kind: the keyword fallback
    (None, "HTTP 429", R),
    ("bogus", "视频不存在", E.ErrorKind.PERMANENT),
    ("", OSError(28, "No space left on device"), L),
])
def test_refine_kind_turns_only_transient_and_rate_limited_into_local(kind, text, want):
    assert E.refine_kind(kind, text) is want


def test_local_error_classes():
    d, n = E.DiskFullError(), E.NetworkDownError()
    assert (d.kind, d.local, str(d)) == (L, "disk", "磁盘空间不足")
    assert (n.kind, n.local, str(n)) == (L, "net", "网络不可用")
    assert E.DiskFullError("OSError: [Errno 28] x").local == "disk" and str(E.DiskFullError("自定义")) == "自定义"
    root = E.LocalError(local="root")
    assert (root.local, str(root)) == ("root", "下载目录不可用")
    assert E.LocalError("下载盘拔了", local="root").local == "root"
    assert E.LocalError("OSError: [Errno 28] No space left on device").local == "disk", "read from the message"
    assert E.LocalError("getaddrinfo failed").local == "net"
    bare = E.LocalError()
    assert (bare.local, str(bare), bare.kind) == ("", "本机问题", L)
    assert E.LocalError("x", kind=T).kind is T and E.NetworkDownError(local="root").local == "root"
    for e in (d, n, root):
        assert isinstance(e, E.EngineError) and isinstance(e, RuntimeError), "LISTING_ERRORS catch it"
        assert not isinstance(e, (E.TransientError, E.RateLimitedError)), "except Transient / RateLimited misses it"
    assert E.ErrorKind("local") is L and set(E.LOCAL_LABELS) == {"disk", "root", "net"}


@pytest.mark.parametrize("exc, local, msg", [
    (E.DiskFullError(), "disk", "磁盘空间不足"),
    (E.NetworkDownError("ConnectionError: [Errno 11001] getaddrinfo failed"), "net",
     "ConnectionError: [Errno 11001] getaddrinfo failed"),
    (E.LocalError("下载盘拔了", local="root"), "root", "下载盘拔了"),
    (OSError(28, "No space left on device"), "disk", "OSError: [Errno 28] No space left on device"),
    (_os(112, "磁盘空间不足。"), "disk", "OSError: [WinError 112] 磁盘空间不足。"),
    (_caused(RuntimeError("write failed"), OSError(28, "x")), "disk", "RuntimeError: write failed"),
    (_wrapped(_dns()), "net", None),
    (E.EngineError("plain", L), "", "plain"),
    (E.EngineError("", L), "", "本机问题"),
], ids=_id)
def test_error_event_for_local(exc, local, msg):
    ev = error_event_for(exc)
    assert (ev["kind"], ev["local"], ev["need_login"], ev["need_verify"]) == ("local", local, False, False)
    if msg is not None:
        assert ev["msg"] == msg


def test_error_event_without_local_has_no_local_key():
    assert error_event_for(OSError("Read timed out")) == {"msg": "OSError: Read timed out", "kind": "transient",
                                                          "need_login": False, "need_verify": False}
    for exc in (E.RateLimitedError("x"), E.TransientError("getaddrinfo failed"), E.NeedVerifyError(),
                KeyboardInterrupt(), ConnectionRefusedError(10061, "refused"), E.LocalError("x", kind=T)):
        assert "local" not in error_event_for(exc), exc


def test_emitter_error_event_local_field():
    buf = io.StringIO()
    em = Emitter(buf)
    em.error("磁盘空间不足", local="disk")                   # no kind: local means kind "local"
    em.error(**error_event_for(E.NetworkDownError()))       # what the worker sends
    em.error("x", kind="transient")
    em.error("y", kind="rate_limited", local="net")          # an explicit kind stays
    evs = _events(buf)
    assert [(e["kind"], e.get("local")) for e in evs] == [("local", "disk"), ("local", "net"), ("transient", None),
                                                          ("rate_limited", "net")]
    assert evs[2] == {"t": "error", "msg": "x", "kind": "transient", "need_login": False, "need_verify": False}


# ---------------------------------------------------------------- v0.12 C4: a local file failure
def test_emitter_local_file_failure_counts_but_is_no_failed_file(og_tmp):
    buf = io.StringIO()
    em = Emitter(buf)
    folder = og_tmp / "weibo" / "someone"
    em.file("fail", str(folder / "a.jpg"), "磁盘空间不足", local=True)
    em.file("fail", str(folder / "b.jpg"), "HTTP 500")
    em.file("ok", str(folder / "c.jpg"), local=True)          # only a failure can be local
    em.file("skip", str(folder / "d.jpg"), local=True)
    em.done()
    evs = _events(buf)
    files = [e for e in evs if e["t"] == "file"]
    assert files[0] == {"t": "file", "status": "fail", "path": str(folder / "a.jpg"), "msg": "磁盘空间不足",
                        "local": True}
    assert all("local" not in e for e in files[1:])
    assert (em.ok, em.skip, em.fail, em.local_fail) == (1, 1, 2, 1)
    assert em.failed == [str(folder / "b.jpg")], "the local failure is no failed file of the listing"
    assert list(em.folders) == [str(folder)]
    assert evs[-1]["fail"] == 2
    assert common.failed_names(em, folder) == ["b.jpg"]


def test_emitter_tells_local_failures_by_their_text_and_stops_the_task(og_tmp):
    """G3: a fail whose message is a full disk is local by itself (and stops the task: ``local_error``); one whose
    message is a network that is down -- or a LocalError's text -- only once the task was stopped; ``stop_local``
    keeps the first stop; saved / local folders; the ``route`` event of a resolved short link."""
    folder = og_tmp / "weibo" / "someone"
    buf = io.StringIO()
    em = Emitter(buf)
    em.file("ok", str(folder / "a.jpg"))
    em.file("fail", str(folder / "b.jpg"), "NetworkDownError: 网络不可用")         # nothing stopped the task yet
    em.file("fail", str(folder / "c.jpg"), "ConnectionError: getaddrinfo failed")
    assert em.local_fail == 0 and em.local_error is None and len(em.failed) == 2
    em.file("fail", str(og_tmp / "x" / "d.mp4"), "OSError: [Errno 28] No space left on device")
    assert em.local_fail == 1 and isinstance(em.local_error, E.LocalError) and em.local_error.local == "disk"
    em.file("fail", str(folder / "e.jpg"), "ConnectionError: getaddrinfo failed")  # now: local
    em.file("fail", str(folder / "f.jpg"), "NetworkDownError: 网络不可用")
    em.file("fail", str(folder / "g.jpg"), "HTTP 404")                              # never
    em.file("fail", str(folder / "h.jpg"), "No space left on device", dry_run=True)  # a probe: never
    assert em.local_fail == 3 and [Path(p).name for p in em.failed] == ["b.jpg", "c.jpg", "g.jpg", "h.jpg"]
    assert list(em.saved_folders) == [str(folder)] and list(em.local_folders) == [str(og_tmp / "x"), str(folder)]
    assert em.local_msg == "OSError: [Errno 28] No space left on device"
    first = em.local_error
    assert em.stop_local(E.NetworkDownError("later")) is first, "the first stop is kept"
    em2 = Emitter(io.StringIO())
    stop = em2.stop_local(OSError(28, "No space left on device"))
    assert isinstance(stop, E.LocalError) and stop.local == "disk" and em2.local_error is stop
    em.route("https://www.douyin.com/user/MS4wLjABAAAA1", "profile")
    assert _events(buf)[-1] == {"t": "route", "url": "https://www.douyin.com/user/MS4wLjABAAAA1", "kind": "profile"}


def test_a_local_file_failure_never_lands_in_the_marker(og_tmp, monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)
    folder = og_tmp / "weibo" / "someone"
    folder.mkdir(parents=True)
    em = Emitter(io.StringIO())
    em.file("fail", str(folder / "a.jpg"), "磁盘空间不足", local=True)
    common.finish_listing(em, folder, complete=True)
    common.settle_listings(em)
    assert not common.IncompleteMarker(folder).exists(), "nothing that could be given up"
    em.file("fail", str(folder / "b.jpg"), "HTTP 500")
    common.settle_listings(em)
    st = common.IncompleteMarker(folder).read()
    assert (st["kind"], st["failed"]) == (common.FAILED, ["b.jpg"])


# ---------------------------------------------------------------- v0.12 C3: engines/common.py
@pytest.mark.parametrize("err, cls", [
    (OSError(28, "No space left on device"), E.DiskFullError),
    (_os(112, "磁盘空间不足。"), E.DiskFullError),
    (_dns(), E.NetworkDownError),
    (_wrapped(_dns()), E.NetworkDownError),
    (_caused(KeyError("data"), _os(10051)), E.NetworkDownError),
    (ConnectionRefusedError(10061, "refused"), E.TransientError),
    (OSError("Read timed out"), E.TransientError),
    (RuntimeError("HTTP 429 Too Many Requests"), E.RateLimitedError),
    (ValueError("视频不存在"), E.PermanentError),
], ids=_id)
def test_as_engine_error_maps_local_problems(err, cls):
    e = common.as_engine_error(err)
    assert type(e) is cls and e.__cause__ is err
    assert str(err) in str(e), "the original text is kept"


def test_as_engine_error_keeps_engine_errors_as_they_are():
    for e in (E.TransientError("getaddrinfo failed"), E.RateLimitedError("[Errno 28] x"), E.DiskFullError()):
        assert common.as_engine_error(e) is e, "refining an engine's own kind is the worker's job"


@pytest.mark.parametrize("err", [E.DiskFullError(), E.NetworkDownError("x"), OSError(28, "No space left on device"),
                                 _wrapped(_dns())], ids=["DiskFullError", "NetworkDownError", "ENOSPC", "requests-dns"])
@pytest.mark.parametrize("n_posts", [0, 7])
def test_listing_interrupted_reraises_a_local_error_without_a_marker(og_tmp, monkeypatch, err, n_posts):
    monkeypatch.setattr(base, "DRY_RUN", False)
    folder = og_tmp / "weibo" / "someone"
    folder.mkdir(parents=True)
    buf = io.StringIO()
    em = Emitter(buf)
    with pytest.raises(E.LocalError) as ex:
        common.listing_interrupted(em, folder, err, n_posts, "某人的微博列表")
    assert ex.value is err or ex.value.__cause__ is err
    assert not common.IncompleteMarker(folder).exists() and not em.incomplete
    assert "获取中断" not in buf.getvalue()


def test_listing_interrupted_inside_except_listing_errors(og_tmp, monkeypatch):
    """微博 / Instagram: ``except LISTING_ERRORS`` catches EngineErrors too (RuntimeError) - a LocalError raised in the
    listing must leave it, not become a listing gap."""
    monkeypatch.setattr(base, "DRY_RUN", False)
    folder = og_tmp / "weibo" / "someone"
    folder.mkdir(parents=True)
    em = Emitter(io.StringIO())
    with pytest.raises(E.DiskFullError):
        try:
            raise E.DiskFullError("OSError: [Errno 28] No space left on device")
        except common.LISTING_ERRORS as e:
            common.listing_interrupted(em, folder, e, 12, "列表")
    assert not common.IncompleteMarker(folder).exists()


def test_listing_interrupted_by_the_platform_is_unchanged(og_tmp, monkeypatch):
    monkeypatch.setattr(base, "DRY_RUN", False)
    folder = og_tmp / "weibo" / "someone"
    folder.mkdir(parents=True)
    buf = io.StringIO()
    em = Emitter(buf)
    with pytest.raises(E.TransientError):
        common.listing_interrupted(em, folder, OSError("Read timed out"), 0)
    assert not common.IncompleteMarker(folder).exists()
    common.listing_interrupted(em, folder, E.RateLimitedError("HTTP 412"), 3, "投稿列表")
    st = common.IncompleteMarker(folder).read()
    assert st["kind"] == common.INTERRUPTED and st["reason"] == "rate_limited: HTTP 412" and em.incomplete
    assert "投稿列表获取中断（HTTP 412）" in buf.getvalue()


# ---------------------------------------------------------------- v0.12 C3: the real worker loop
def _raise_disk():
    raise E.DiskFullError("OSError: [Errno 28] No space left on device")


def _raise_enospc():
    raise OSError(28, "No space left on device")


def _raise_dns():
    raise _wrapped(_dns())


@pytest.mark.parametrize("fail, local", [(_raise_disk, "disk"), (_raise_enospc, "disk"), (_raise_dns, "net")],
                         ids=["DiskFullError", "ENOSPC", "requests-dns"])
def test_run_worker_reports_a_local_error(monkeypatch, og_tmp, fail, local):
    """A 微博-style listing (``except LISTING_ERRORS`` -> ``listing_interrupted``) that hits this machine's problem
    after a saved file: one error event of kind local, no 「列表获取中断」 (no listing gap of the platform)."""
    from cozone.core import worker
    from cozone.core.models import TaskSpec

    monkeypatch.setattr(base, "DRY_RUN", False)
    folder = og_tmp / "weibo" / "someone"

    class Engine:
        def run(self, spec, em):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "a.jpg").write_bytes(b"x")
            em.file("ok", str(folder / "a.jpg"))
            try:
                fail()
            except common.LISTING_ERRORS as e:
                common.listing_interrupted(em, folder, e, 1, "某人的微博列表")

    import cozone.engines as eng

    monkeypatch.setattr(worker, "_find_ffmpeg", lambda spec: None)
    monkeypatch.setattr(eng, "get_engine", lambda p: Engine())
    buf = io.StringIO()
    worker.run_worker(TaskSpec(url="https://weibo.com/u/2803301701", platform="weibo", kind="profile",
                               out_dir=str(og_tmp)), Emitter(buf))
    evs = _events(buf)
    err = [e for e in evs if e["t"] == "error"]
    assert len(err) == 1 and (err[0]["kind"], err[0]["local"]) == ("local", local)
    assert not any("获取中断" in e.get("msg", "") for e in evs if e["t"] == "log"), "no listing gap of the platform"
    # (G3: no _listing_cut -- the folder that got the saved file is marked LOCAL_CUT_REASON, done is incomplete)
    st = common.IncompleteMarker(folder).read()
    assert (st["kind"], st["reason"], st["failed"]) == (common.INTERRUPTED, common.LOCAL_CUT_REASON, [])
    assert evs[-1]["t"] == "done" and evs[-1]["incomplete"] is True
