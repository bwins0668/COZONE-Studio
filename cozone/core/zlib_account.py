"""User-authorized Z-Library account session: fixed endpoints, bounded cookies.

The password is used only inside one owned-worker login exchange and is never
persisted or logged. Only server-issued cookies for z-lib.id are stored,
DPAPI-protected for the current Windows user. Every exchange reuses the media
transport's disposable owned worker, and the worker re-validates the whole
policy (endpoint, form schema, cookie bounds) before any network access.
"""
from __future__ import annotations

from email.utils import parsedate_to_datetime
from .legacy_names import legacy_schema
from http.cookies import CookieError, SimpleCookie
import json
from pathlib import Path
import re
import threading
import time
from urllib.parse import quote, urlencode, urlsplit

from . import media_transport as T

ORIGIN = "https://z-lib.id"
HOST = "z-lib.id"
MAX_COOKIES = 8
MAX_STATE_SECONDS = 7 * 86400

SCHEMA = "cozone.zlib-account.v1"
STORE_FILENAME = "zlib_account.bin"
_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "Chrome/140.0.0.0 Safari/537.36")
_COOKIE_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_COOKIE_VALUE = re.compile(r"[A-Za-z0-9_.%+/\-]{1,2048}\Z")
_ITEM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}\Z")
_EMAIL = re.compile(r"[^\s@<>()]{1,128}@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,63}\Z")
_TOKEN = re.compile(r"[A-Za-z0-9]{20,128}\Z")
_FILE_PATH = re.compile(r"/dl/[A-Za-z0-9_-]{1,200}(?:/[A-Za-z0-9_-]{1,200})?\Z")
_FILE_QUERY = re.compile(r"[A-Za-z0-9_.%=&-]{1,512}\Z")
_STATE_KEYS = frozenset(("name", "value", "expires"))


class ZlibAccountError(T.MediaTransportError):
    """A fixed Z-Library account exchange failed; text never carries secrets."""


def _need(condition, message="Z-Library 会话策略无效"):
    if not condition:
        raise ZlibAccountError(message)


def _bounded_text(value, maximum):
    _need(isinstance(value, str) and 0 < len(value) <= maximum
          and not any(ord(char) < 32 or ord(char) == 127 for char in value))
    return value


def _spec(endpoint, params):
    """Pure exact endpoint/form schema; re-validated independently in the worker."""
    _need(isinstance(endpoint, str) and isinstance(params, dict)
          and all(isinstance(key, str) for key in params))
    if endpoint == "login_page":
        _need(not params)
        return ORIGIN + "/login", "GET", None
    if endpoint == "auth_status":
        _need(not params)
        return ORIGIN + "/api/auth-status", "GET", None
    if endpoint == "profile":
        _need(not params)
        return ORIGIN + "/profile", "GET", None
    if endpoint == "verify_page":
        _need(not params)
        return ORIGIN + "/verify-email", "GET", None
    if endpoint == "resend_verification":
        _need(set(params) == {"token"})
        token = _bounded_text(params["token"], 128)
        _need(_TOKEN.fullmatch(token) is not None, "验证安全令牌无效")
        body = urlencode({"_token": token}).encode("utf-8")
        _need(len(body) <= 512)
        return ORIGIN + "/email/verification-notification", "POST", body
    if endpoint == "search":
        _need(set(params) <= {"q", "page"})
        query = _bounded_text(params.get("q", ""), 256).strip()
        _need(bool(query))
        page = params.get("page", 1)
        _need(type(page) is int and 1 <= page <= 1000)
        fields = {"q": query}
        if page != 1:
            fields["page"] = str(page)
        return ORIGIN + "/s?" + urlencode(fields), "GET", None
    if endpoint == "detail":
        _need(set(params) == {"id"} and _ITEM_ID.fullmatch(params["id"]))
        return ORIGIN + "/book/" + quote(params["id"], safe=""), "GET", None
    if endpoint == "login":
        _need(set(params) == {"email", "password", "token"})
        email = _bounded_text(params["email"], 254)
        _need(_EMAIL.fullmatch(email) is not None, "邮箱格式无效")
        password = _bounded_text(params["password"], 256)
        token = _bounded_text(params["token"], 128)
        _need(_TOKEN.fullmatch(token) is not None, "登录安全令牌无效")
        body = urlencode({"_token": token, "email": email, "password": password}).encode("utf-8")
        _need(len(body) <= 8192)
        return ORIGIN + "/login", "POST", body
    _need(endpoint == "file" and set(params) == {"url"})
    url = _bounded_text(params["url"], 4096)
    parts = urlsplit(url)
    _need(parts.scheme == "https" and parts.hostname == HOST and parts.port in (None, 443)
          and parts.username is None and parts.password is None and not parts.fragment
          and _FILE_PATH.fullmatch(parts.path) is not None
          and (not parts.query or _FILE_QUERY.fullmatch(parts.query) is not None),
          "Z-Library 文件地址不符合已观察的下载入口")
    return url, "GET", None


def _state(value, *, now=None):
    now = time.time() if now is None else now
    _need(isinstance(value, list) and len(value) <= MAX_COOKIES, "Z-Library 会话状态无效")
    result, seen = [], set()
    for row in value:
        _need(isinstance(row, dict) and set(row) == _STATE_KEYS
              and isinstance(row["name"], str) and _COOKIE_NAME.fullmatch(row["name"])
              and isinstance(row["value"], str) and _COOKIE_VALUE.fullmatch(row["value"])
              and type(row["expires"]) in (int, float)
              and now - 60 <= row["expires"] <= now + MAX_STATE_SECONDS + 5,
              "Z-Library 会话状态无效")
        if row["name"] in seen:
            continue
        seen.add(row["name"])
        if row["expires"] > now:
            result.append(dict(row))
    return result


def _merge_cookies(state, response, url, now=None):
    now = time.time() if now is None else now
    if urlsplit(url).hostname != HOST:
        return _state(state, now=now)
    result = {row["name"]: row for row in _state(state, now=now)}
    headers = response.headers.get_all("Set-Cookie", [])
    _need(len(headers) <= 16, "Z-Library 响应状态过多")
    for raw in headers:
        if not isinstance(raw, str) or len(raw) > 4096:
            continue
        parsed = SimpleCookie()
        try:
            parsed.load(raw)
        except CookieError:
            continue
        for name, morsel in parsed.items():
            if not _COOKIE_NAME.fullmatch(name):
                continue
            domain = morsel["domain"].lower().removeprefix(".")
            if domain and domain != HOST:
                continue
            if morsel["path"] not in ("", "/"):
                continue
            value = morsel.value
            if not value or not _COOKIE_VALUE.fullmatch(value):
                result.pop(name, None)
                continue
            expires = now + MAX_STATE_SECONDS
            try:
                if morsel["max-age"]:
                    expires = min(expires, now + int(morsel["max-age"]))
                elif morsel["expires"]:
                    expires = min(expires, parsedate_to_datetime(morsel["expires"]).timestamp())
            except (ValueError, TypeError, OverflowError):
                continue
            if expires <= now:
                result.pop(name, None)
            else:
                result[name] = {"name": name, "value": value, "expires": expires}
    return list(result.values())[:MAX_COOKIES]


def worker_policy(request):
    """Worker-side validation; no files, network or profile reads."""
    _need(request.get("operation") in ("metadata", "probe", "download") and "user_agent" not in request)
    _need(set(request) <= {"operation", "url", "referer", "max_bytes", "io_timeout", "proxy", "timeout",
                           "allow_loopback", "fixture_scope", "_fixture_origins", "zlib_session"})
    value = request["zlib_session"]
    _need(isinstance(value, dict) and set(value) == {"policy", "endpoint", "params", "state"}
          and value["policy"] == "zlibrary")
    url, method, body = _spec(value["endpoint"], value["params"])
    _need(request.get("url") == url and request.get("referer") == "")
    if value["endpoint"] == "file":
        _need(request["operation"] in ("probe", "download"))
    else:
        _need(request["operation"] == "metadata")
    return {"policy": "zlibrary", "endpoint": value["endpoint"], "url": url, "method": method,
            "body": body, "state": _state(value["state"]),
            "capture_redirect": value["endpoint"] == "login"}


def worker_headers(policy, current):
    if urlsplit(current).hostname != HOST:
        return {}  # a file redirect hop never carries account cookies
    headers = {"User-Agent": _AGENT, "Accept-Language": "en-US,en;q=0.9", "Referer": ORIGIN + "/"}
    sent = [row["name"] + "=" + row["value"] for row in _state(policy["state"])]
    if sent:
        headers["Cookie"] = "; ".join(sent)
    if policy["method"] == "POST":
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        headers["Origin"] = ORIGIN
    return headers


def worker_response(policy, response, current):
    policy["state"] = _merge_cookies(policy["state"], response, current)


def worker_result(policy, body):
    return _state(policy["state"])


def _exchange(endpoint, params, state, cancel, deadline, proxy):
    url, _method, _body = _spec(endpoint, params)
    T._check(cancel, deadline)
    request = {"operation": "metadata", "url": url, "referer": "", "max_bytes": T.MAX_METADATA_BYTES,
               "io_timeout": 10.0, "proxy": proxy,
               "zlib_session": {"policy": "zlibrary", "endpoint": endpoint, "params": params, "state": state}}
    result = T._run_owned(request, cancel=cancel, deadline=deadline)
    allowed = (200, 302, 303) if endpoint in ("login", "resend_verification") else (200,)
    _need(type(result.get("status")) is int and result["status"] in allowed,
          "Z-Library 登录响应状态超出预期")
    body = T.base64.b64decode(result["body"], validate=True)
    _need(len(body) <= T.MAX_METADATA_BYTES and result.get("body_truncated") is False)
    new_state = _state(result.get("public_session_state"))
    response = T.MetadataResponse(result["url"], body, result["content_type"], result["status"],
                                  result["headers"], False, result["total_bytes"])
    return response, new_state


class _Secrets:
    def __init__(self):
        from .legacy_names import LEGACY_ZLIB_ENTROPY
        from .proxy_secrets import DPAPISecrets

        class _ZlibSecrets(DPAPISecrets):
            _entropy = b"COZONE/zlib-account/v1"
            _legacy_entropy = LEGACY_ZLIB_ENTROPY

        self._impl = _ZlibSecrets()

    def protect(self, value: bytes) -> str:
        return self._impl.protect(value)

    def unprotect(self, value: str) -> bytes:
        return self._impl.unprotect(value)


class ZlibAccount:
    """One user-authorized account; cookies in RAM, DPAPI-protected at rest."""

    def __init__(self, root=None, *, exchange=None):
        self._lock = threading.RLock()
        self._root = Path(root) if root is not None else None
        self._exchange = exchange if exchange is not None else _exchange
        self._state: list = []
        self._email = ""
        self._saved_at = 0.0
        self._load()

    def _path(self) -> Path:
        return self._root / STORE_FILENAME if self._root is not None else _store_path()

    def _load(self):
        try:
            path = self._path()
            raw = path.read_bytes()
            if len(raw) > 64 * 1024:
                return
            data = json.loads(_Secrets().unprotect(raw.decode("ascii")))
            if not isinstance(data, dict) or data.get("schema") not in (SCHEMA, legacy_schema(SCHEMA)):
                return
            email = data.get("email", "")
            cookies = _state(data.get("cookies", []))
            with self._lock:
                self._email = email if isinstance(email, str) and len(email) <= 254 else ""
                self._state = cookies
        except (OSError, ValueError, TypeError, RuntimeError):
            return  # an unreadable secret file means logged out, never a crash

    def _persist(self):
        from .proxy_secrets import private_write

        payload = json.dumps(dict(schema=SCHEMA, email=self._email, cookies=self._state),
                             ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        private_write(self._path(), _Secrets().protect(payload).encode("ascii"))
        self._saved_at = time.monotonic()

    @property
    def email(self):
        with self._lock:
            return self._email

    @property
    def logged_in(self):
        with self._lock:
            return any(row["name"] != "XSRF-TOKEN" for row in _state(self._state))

    def logout(self):
        with self._lock:
            self._state, self._email = [], ""
        try:
            self._path().unlink(missing_ok=True)
        except OSError:
            pass
        invalidate_active()

    def login(self, email, password, *, cancel=None, timeout=45, proxy=None):
        if not isinstance(email, str) or not _EMAIL.fullmatch(email.strip()):
            raise ZlibAccountError("请输入有效的 Z-Library 注册邮箱")
        if not isinstance(password, str) or not 1 <= len(password) <= 256:
            raise ZlibAccountError("请输入密码（不超过256字符）")
        email = email.strip()
        deadline = time.monotonic() + T._timeout(timeout, 120)
        with self._lock:
            response, state = self._exchange("login_page", {}, [], cancel, deadline, proxy)
            match = re.search(rb'name="_token"[^>]*value="([A-Za-z0-9]{20,128})"', response.body)
            if match is None:
                match = re.search(rb'value="([A-Za-z0-9]{20,128})"[^>]*name="_token"', response.body)
            if match is None:
                raise ZlibAccountError("登录页结构已变化，未找到安全令牌；请稍后重试")
            token = match.group(1).decode("ascii")
            try:
                response, state = self._exchange("login", {"email": email, "password": password,
                                                           "token": token}, state, cancel, deadline, proxy)
            finally:
                password = ""  # the plaintext never leaves this call
            response, state = self._exchange("auth_status", {}, state, cancel, deadline, proxy)
            try:
                payload = json.loads(response.body.decode("utf-8-sig"))
            except (UnicodeError, ValueError):
                raise ZlibAccountError("登录校验响应无效；请稍后重试") from None
            if not isinstance(payload, dict) or payload.get("authenticated") is not True:
                raise ZlibAccountError("账号或密码错误，或站点要求人工验证；未登录")
            user = payload.get("user")
            shown = user.get("email") if isinstance(user, dict) else None
            self._state = state
            self._email = shown if isinstance(shown, str) and len(shown) <= 254 else email
            self._persist()
            invalidate_active()
            return self._email

    def check(self, *, cancel=None, timeout=20, proxy=None):
        deadline = time.monotonic() + T._timeout(timeout, 60)
        with self._lock:
            state = list(self._state)
        if not state:
            return False
        try:
            response, new_state = self._exchange("auth_status", {}, state, cancel, deadline, proxy)
            payload = json.loads(response.body.decode("utf-8-sig"))
            ok = isinstance(payload, dict) and payload.get("authenticated") is True
        except (T.MediaTransportError, ValueError, UnicodeError):
            return False
        with self._lock:
            self._state = new_state
        return ok

    def account_status(self, *, cancel=None, timeout=25, proxy=None):
        """Diagnose why downloads may be gated: ``{authenticated, is_premium, email_verified}``.

        ``auth-status`` gives authentication + premium; the profile page reveals an
        unconfirmed e-mail banner when present. Values are True/False/None(unknown).
        """
        deadline = time.monotonic() + T._timeout(timeout, 90)
        with self._lock:
            if not self.logged_in:
                return {"authenticated": False, "is_premium": None, "email_verified": None}
            state = list(self._state)
        result = {"authenticated": True, "is_premium": None, "email_verified": None}
        try:
            response, state = self._exchange("auth_status", {}, state, cancel, deadline, proxy)
            payload = json.loads(response.body.decode("utf-8-sig"))
            if isinstance(payload, dict):
                result["authenticated"] = payload.get("authenticated") is True
                user = payload.get("user")
                if isinstance(user, dict) and isinstance(user.get("is_premium"), bool):
                    result["is_premium"] = user["is_premium"]
        except (T.MediaTransportError, ValueError, UnicodeError):
            return result
        try:
            response, state = self._exchange("profile", {}, state, cancel, deadline, proxy)
            body = response.body.decode("utf-8", "replace")
            if re.search(r"confirm your account|verify-email|Send the e-mail|验证您的邮箱|确认您的账户",
                         body, re.I):
                result["email_verified"] = False
            elif result["authenticated"]:
                result["email_verified"] = True
        except (T.MediaTransportError, ValueError, UnicodeError):
            pass
        with self._lock:
            self._state = state
        return result

    def verification_status(self, *, cancel=None, timeout=20, proxy=None):
        status = self.account_status(cancel=cancel, timeout=timeout, proxy=proxy)
        if status["email_verified"] is False:
            return "unverified"
        if status["email_verified"] is True:
            return "verified"
        return "unknown"

    def resend_verification(self, *, cancel=None, timeout=30, proxy=None):
        """Trigger the site's confirmation e-mail; returns True when accepted."""
        deadline = time.monotonic() + T._timeout(timeout, 90)
        with self._lock:
            if not self.logged_in:
                raise ZlibAccountError("Z-Library 未登录；请先登录账号")
            state = list(self._state)
        response, state = self._exchange("verify_page", {}, state, cancel, deadline, proxy)
        match = re.search(rb'name="_token"[^>]*value="([A-Za-z0-9]{20,128})"', response.body)
        if match is None:
            match = re.search(rb'value="([A-Za-z0-9]{20,128})"[^>]*name="_token"', response.body)
        if match is None:
            raise ZlibAccountError("验证页结构已变化，未找到安全令牌；请到 z-lib.id 网页手动重发验证邮件")
        token = match.group(1).decode("ascii")
        response, state = self._exchange("resend_verification", {"token": token}, state,
                                         cancel, deadline, proxy)
        with self._lock:
            self._state = state
        return response.status in (200, 302, 303)

    def fetch(self, endpoint, params=None, *, cancel=None, timeout=25, proxy=None):
        params = {} if params is None else params
        _spec(endpoint, params)
        deadline = time.monotonic() + T._timeout(timeout, 120)
        with self._lock:
            if not self.logged_in:
                raise ZlibAccountError("Z-Library 未登录；请先在电子书页登录账号")
            state = list(self._state)
        response, new_state = self._exchange(endpoint, params, state, cancel, deadline, proxy)
        if endpoint in ("search", "detail") and urlsplit(response.url).path.startswith("/login"):
            raise ZlibAccountError("Z-Library 登录已失效，请重新登录")
        with self._lock:
            if new_state != self._state:
                self._state = new_state
                if time.monotonic() - self._saved_at >= 60:
                    try:
                        self._persist()
                    except (OSError, RuntimeError, ValueError):
                        pass  # RAM session stays usable; persistence is best effort
        return response

    def file_policy(self, url):
        _spec("file", {"url": url})
        with self._lock:
            if not self.logged_in:
                raise ZlibAccountError("Z-Library 未登录；请先在电子书页登录账号")
            return {"policy": "zlibrary", "endpoint": "file", "params": {"url": url},
                    "state": [dict(row) for row in self._state]}


def _store_path() -> Path:
    from .settings import app_dir

    return app_dir() / STORE_FILENAME


_ACTIVE = None
_ACTIVE_KEY = None
_ACTIVE_LOCK = threading.Lock()


def invalidate_active():
    global _ACTIVE, _ACTIVE_KEY
    with _ACTIVE_LOCK:
        _ACTIVE, _ACTIVE_KEY = None, None


def active_account():
    """The persisted account for this Windows user, or None; safe in workers."""
    global _ACTIVE, _ACTIVE_KEY
    with _ACTIVE_LOCK:
        try:
            stat = _store_path().stat()
            key = (stat.st_mtime_ns, stat.st_size)
        except (OSError, ValueError, RuntimeError):
            _ACTIVE, _ACTIVE_KEY = None, None
            return None
        if _ACTIVE is None or _ACTIVE_KEY != key:
            try:
                _ACTIVE = ZlibAccount()
            except (OSError, ValueError, RuntimeError):
                _ACTIVE = None
            _ACTIVE_KEY = key
        return _ACTIVE


__all__ = ["ZlibAccount", "ZlibAccountError", "active_account", "invalidate_active",
           "worker_policy", "worker_headers", "worker_response", "worker_result",
           "ORIGIN", "HOST", "STORE_FILENAME"]
