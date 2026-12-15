"""Fixed public-catalogue protocols, not an arbitrary authenticated HTTP client.

Only Bilibili's server-issued visitor state lives in RAM.  Account credentials,
browser profiles, caller headers, arbitrary URLs and persistent cookie files are
not inputs.  Every exchange uses the media transport's disposable owned worker.
"""
from __future__ import annotations

import base64
from collections import OrderedDict
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from http.cookies import CookieError, SimpleCookie
import json
import re
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urlsplit

import requests
from requests.adapters import HTTPAdapter

from .. import __version__
from . import media_transport as T

if TYPE_CHECKING:
    from .source_health_router import SourceHealthRouter

MAX_STATE_SECONDS = 600
_COOKIE_NAMES = frozenset(("buvid3", "buvid4", "b_nut"))
_STATE_KEYS = frozenset(("name", "value", "domain", "host_only", "expires"))
_BILI_HOSTS = frozenset(("www.bilibili.com", "api.bilibili.com"))
_BILI_PATHS = {
    "home": ("www.bilibili.com", "/"),
    "fingerprint": ("api.bilibili.com", "/x/frontend/finger/spi"),
    "search": ("api.bilibili.com", "/x/web-interface/search/type"),
    "view": ("api.bilibili.com", "/x/web-interface/view"),
    "playurl": ("api.bilibili.com", "/x/player/playurl"),
}
_NETEASE_PATHS = {
    "search": "/api/cloudsearch/pc",
    "detail": "/api/v3/song/detail",
    "player": "/api/song/enhance/player/url",
    "player_v1": "/api/song/enhance/player/url/v1",
}
_BILI_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "Chrome/140.0.0.0 Safari/537.36")


class PublicSourceSessionError(T.MediaTransportError):
    """A fixed public source failed; messages never contain cookie values."""


def _need(condition, message="公开来源请求策略无效"):
    if not condition:
        raise PublicSourceSessionError(message)


def _integer(value, low, high):
    _need(type(value) is int and low <= value <= high)
    return value


def _query(value):
    _need(isinstance(value, str) and 0 < len(value.strip()) <= 256
          and not any(ord(char) < 32 or ord(char) == 127 for char in value))
    return value.strip()


def _bvid(value):
    _need(isinstance(value, str) and re.fullmatch(r"BV[A-Za-z0-9]{10}", value) is not None)
    return value


def _ids(value):
    if isinstance(value, str):
        _need(len(value) <= 256)
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            raise PublicSourceSessionError("公开来源作品编号无效") from None
    _need(isinstance(value, list) and 0 < len(value) <= 10)
    return [_integer(item, 1, 2 ** 63 - 1) for item in value]


def _spec(policy, endpoint, params):
    """Pure exact endpoint/form schema; used independently again in the worker."""
    _need(isinstance(policy, str) and policy in ("bilibili", "netease_public") and isinstance(endpoint, str))
    _need(isinstance(params, dict) and all(isinstance(key, str) for key in params))
    if policy == "bilibili":
        _need(endpoint in _BILI_PATHS)
        host, path = _BILI_PATHS[endpoint]
        if endpoint in ("home", "fingerprint"):
            _need(not params)
            fields = {}
        elif endpoint == "search":
            _need(set(params) <= {"search_type", "keyword", "page", "page_size", "tids", "platform"}
                  and params.get("search_type", "video") == "video"
                  and type(params.get("tids", 3)) is int and params.get("tids", 3) == 3
                  and params.get("platform", "pc") == "pc")
            fields = {"search_type": "video", "keyword": _query(params.get("keyword")),
                      "page": _integer(params.get("page", 1), 1, 10000),
                      "page_size": _integer(params.get("page_size", 20), 1, 30), "tids": 3}
            if "platform" in params:
                fields["platform"] = "pc"
        elif endpoint == "view":
            _need(set(params) == {"bvid"})
            fields = {"bvid": _bvid(params["bvid"])}
        else:
            _need(set(params) <= {"bvid", "cid", "fnval", "fourk"}
                  and params.get("fnval", 16) == 16 and type(params.get("fnval", 16)) is int
                  and params.get("fourk", 0) == 0 and type(params.get("fourk", 0)) is int)
            fields = {"bvid": _bvid(params.get("bvid")), "cid": _integer(params.get("cid"), 1, 2 ** 63 - 1),
                      "fnval": 16, "fourk": 0}
        url = "https://" + host + path + (("?" + urlencode(fields)) if fields else "")
        return url, "GET", None
    _need(policy == "netease_public" and endpoint in _NETEASE_PATHS)
    if endpoint == "search":
        _need(set(params) <= {"s", "type", "offset", "limit"}
              and params.get("type", 1) == 1 and type(params.get("type", 1)) is int)
        fields = {"s": _query(params.get("s")), "type": 1,
                  "offset": _integer(params.get("offset", 0), 0, 100000),
                  "limit": _integer(params.get("limit", 20), 1, 30)}
    elif endpoint == "detail":
        _need(set(params) == {"c"})
        value = params["c"]
        if isinstance(value, str):
            _need(len(value) <= 512)
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                raise PublicSourceSessionError("公开来源作品编号无效") from None
        _need(isinstance(value, list) and 0 < len(value) <= 10)
        _need(all(isinstance(row, dict) and set(row) == {"id"} for row in value))
        fields = {"c": json.dumps([{"id": _integer(row["id"], 1, 2 ** 63 - 1)} for row in value],
                                  separators=(",", ":"))}
    elif endpoint == "player":
        _need(set(params) <= {"ids", "br"})
        bitrate = _integer(params.get("br", 128000), 64000, 320000)
        _need(bitrate in (64000, 96000, 128000, 192000, 256000, 320000))
        fields = {"ids": json.dumps(_ids(params.get("ids")), separators=(",", ":")), "br": bitrate}
    else:
        _need(set(params) <= {"ids", "level", "encodeType"}
              and params.get("level", "standard") == "standard"
              and params.get("encodeType", "mp3") == "mp3")
        fields = {"ids": json.dumps(_ids(params.get("ids")), separators=(",", ":")),
                  "level": "standard", "encodeType": "mp3"}
    body = urlencode(fields).encode("ascii")
    _need(len(body) <= 8192)
    return "https://music.163.com" + _NETEASE_PATHS[endpoint], "POST", body


def _cookie_value(value):
    _need(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.%=-]{1,512}", value) is not None,
          "公开访客状态无效")
    return value


def _state(value, *, now=None):
    now = time.time() if now is None else now
    _need(isinstance(value, list) and len(value) <= 3, "公开访客状态无效")
    result, seen = [], set()
    for row in value:
        _need(isinstance(row, dict) and set(row) == _STATE_KEYS and row.get("name") in _COOKIE_NAMES,
              "公开访客状态无效")
        _need(row["name"] not in seen and type(row["host_only"]) is bool and isinstance(row["domain"], str)
              and row["domain"] in _BILI_HOSTS | {"bilibili.com"}
              and (not row["host_only"] or row["domain"] in _BILI_HOSTS), "公开访客状态无效")
        _cookie_value(row["value"])
        _need(type(row["expires"]) in (int, float)
              and now - MAX_STATE_SECONDS <= row["expires"] <= now + MAX_STATE_SECONDS + 5,
              "公开访客状态已失效")
        seen.add(row["name"])
        if row["expires"] > now:
            result.append(dict(row))
    return result


def _merge_cookies(state, response, url, now=None):
    now = time.time() if now is None else now
    host = urlsplit(url).hostname
    _need(host in _BILI_HOSTS)
    result = {row["name"]: row for row in _state(state, now=now)}
    headers = response.headers.get_all("Set-Cookie", [])
    _need(len(headers) <= 32, "公开来源响应状态过多")
    for raw in headers:
        if not isinstance(raw, str) or len(raw) > 4096:
            continue
        parsed = SimpleCookie()
        try:
            parsed.load(raw)
        except CookieError:
            continue
        for name, morsel in parsed.items():
            if name not in _COOKIE_NAMES:
                continue
            raw_domain = morsel["domain"].lower()
            if raw_domain.startswith(".."):
                continue
            domain = raw_domain.removeprefix(".")
            if domain and domain not in (host, "bilibili.com"):
                continue
            if morsel["path"] not in ("", "/") or (not morsel["path"] and urlsplit(url).path != "/"):
                continue
            try:
                value = _cookie_value(morsel.value)
                expires = now + MAX_STATE_SECONDS
                if morsel["max-age"]:
                    age = int(morsel["max-age"])
                    expires = min(expires, now + age)
                elif morsel["expires"]:
                    expires = min(expires, parsedate_to_datetime(morsel["expires"]).timestamp())
            except (PublicSourceSessionError, ValueError, TypeError, OverflowError):
                continue
            if expires <= now:
                result.pop(name, None)
            else:
                result[name] = {"name": name, "value": value, "domain": domain or host,
                                "host_only": not bool(domain), "expires": expires}
    return list(result.values())


def _ready(state):
    sent = {row["name"] for row in _state(state)
            if row["domain"] == "api.bilibili.com"
            or (not row["host_only"] and row["domain"] == "bilibili.com")}
    return {"buvid3", "buvid4"} <= sent


def worker_policy(request):
    """Return validated fixed policy or None; no files, network or profile reads."""
    if "public_session" not in request:
        return None
    _need(request.get("operation") == "metadata" and "user_agent" not in request)
    _need(set(request) <= {"operation", "url", "referer", "max_bytes", "io_timeout", "proxy", "timeout",
                           "allow_loopback", "fixture_scope", "_fixture_origins", "public_session"})
    value = request["public_session"]
    _need(isinstance(value, dict) and set(value) == {"policy", "endpoint", "params", "state"})
    url, method, body = _spec(value["policy"], value["endpoint"], value["params"])
    _need(request.get("url") == url and request.get("referer") == "")
    state = _state(value["state"]) if value["policy"] == "bilibili" else []
    if value["policy"] != "bilibili":
        _need(value["state"] == [])
    return {"policy": value["policy"], "endpoint": value["endpoint"], "url": url,
            "method": method, "body": body, "state": state}


def worker_headers(policy, current):
    if policy["policy"] == "zlibrary":
        from .zlib_account import worker_headers as _zlib_headers

        return _zlib_headers(policy, current)
    if policy["policy"] == "cnhifi":
        from .cnhifi_account import worker_headers as _cnhifi_headers

        return _cnhifi_headers(policy, current)
    _need(current == policy["url"], "公开来源拒绝跨端点或跨域重定向")
    if policy["policy"] == "netease_public":
        return {"User-Agent": f"COZONE/{__version__}", "Referer": "https://music.163.com/",
                "Content-Type": "application/x-www-form-urlencoded"}
    host = urlsplit(current).hostname
    cookies = _state(policy["state"])
    sent = [row["name"] + "=" + row["value"] for row in cookies
            if row["domain"] == host or (not row["host_only"] and host.endswith("." + row["domain"]))]
    headers = {"User-Agent": _BILI_AGENT, "Origin": "https://www.bilibili.com",
               "Referer": "https://www.bilibili.com/"}
    if sent:
        headers["Cookie"] = "; ".join(sent)
    return headers


def worker_response(policy, response, current):
    if policy["policy"] == "zlibrary":
        from .zlib_account import worker_response as _zlib_response

        _zlib_response(policy, response, current)
        return
    if policy["policy"] == "cnhifi":
        from .cnhifi_account import worker_response as _cnhifi_response

        _cnhifi_response(policy, response, current)
        return
    if policy["policy"] == "bilibili":
        policy["state"] = _merge_cookies(policy["state"], response, current)


def worker_result(policy, body):
    if policy["policy"] == "zlibrary":
        from .zlib_account import worker_result as _zlib_result

        return _zlib_result(policy, body)
    if policy["policy"] == "cnhifi":
        from .cnhifi_account import worker_result as _cnhifi_result

        return _cnhifi_result(policy, body)
    state = policy["state"]
    if policy["policy"] == "bilibili" and policy["endpoint"] == "fingerprint":
        try:
            payload = json.loads(body)
            _need(isinstance(payload, dict) and type(payload.get("code")) is int and payload["code"] == 0
                  and isinstance(payload.get("data"), dict),
                  "公开访客初始化失败")
            values = {"buvid3": _cookie_value(payload["data"].get("b_3")),
                      "buvid4": _cookie_value(payload["data"].get("b_4"))}
        except (ValueError, RecursionError, KeyError, TypeError):
            raise PublicSourceSessionError("公开访客初始化响应无效") from None
        state = [row for row in state if row["name"] not in values]
        state += [{"name": name, "value": value, "domain": "bilibili.com", "host_only": False,
                   "expires": time.time() + MAX_STATE_SECONDS} for name, value in values.items()]
    return _state(state) if policy["policy"] == "bilibili" else []


def _exchange(policy_id, endpoint, params, state, cancel, deadline, proxy):
    url, _method, _body = _spec(policy_id, endpoint, params)
    T._check(cancel, deadline)
    _check_proxy(proxy)
    request = {"operation": "metadata", "url": url, "referer": "", "max_bytes": T.MAX_METADATA_BYTES,
               "io_timeout": 10.0, "proxy": proxy,
               "public_session": {"policy": policy_id, "endpoint": endpoint, "params": params, "state": state}}
    result = T._run_owned(request, cancel=cancel, deadline=deadline)
    _need(result.get("url") == url and type(result.get("status")) is int
          and result["status"] in ((200, 302) if policy_id == "bilibili" and endpoint == "home" else (200,)))
    body = base64.b64decode(result["body"], validate=True)
    _need(len(body) <= T.MAX_METADATA_BYTES and result.get("body_truncated") is False)
    new_state = result.get("public_session_state")
    if policy_id == "bilibili":
        new_state = _state(new_state)
    else:
        _need(new_state == [])
    response = T.MetadataResponse(result["url"], body, result["content_type"], result["status"],
                                  result["headers"], False, result["total_bytes"])
    return response, new_state


def _check_proxy(proxy):
    try:
        T._http._proxy(proxy)
    except T._http.ResourceFetchError:
        raise PublicSourceSessionError("公开来源代理配置无效") from None


class BiliGuestSession:
    """One in-memory public visitor; the whole bootstrap/fetch shares a deadline."""
    def __init__(
        self,
        *,
        router: SourceHealthRouter | None = None,
        namespace: str = "music",
        source_id: str = "bilibili",
    ):
        self._state = []
        self._expires = 0.0
        self._proxy = None
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._router = router
        self._namespace = namespace
        self._source_id = source_id

    def fetch(self, endpoint, params=None, *, cancel=None, timeout=25, proxy=None, router: SourceHealthRouter | None = None):
        params = {} if params is None else params
        _spec("bilibili", endpoint, params)
        deadline = time.monotonic() + T._timeout(timeout, 120)
        _check_proxy(proxy)
        active_router = router if router is not None else self._router
        upstream = cancel
        def canceled():
            return self._closed.is_set() or (upstream() if callable(upstream)
                                            else upstream.is_set() if upstream is not None else False)
        cancel = canceled
        while not self._lock.acquire(timeout=.05):
            T._check(cancel, deadline)
        t0 = time.perf_counter()
        try:
            T._check(cancel, deadline)
            state = _state(self._state) if self._expires > time.monotonic() and proxy == self._proxy else []
            if endpoint not in ("home", "fingerprint") and not _ready(state):
                _response, state = _exchange("bilibili", "home", {}, [], cancel, deadline, proxy)
                _response, state = _exchange("bilibili", "fingerprint", {}, state, cancel, deadline, proxy)
            response, state = _exchange("bilibili", endpoint, params, state, cancel, deadline, proxy)
            T._check(cancel, deadline)
            self._state, self._proxy = state, proxy
            self._expires = time.monotonic() + MAX_STATE_SECONDS - 5
            if active_router is not None:
                record_source_exchange(
                    self._namespace,
                    self._source_id,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    ok=True,
                    status_code=response.status,
                    payload=response.body if endpoint not in ("home", "fingerprint") else None,
                    empty_payload=False if endpoint in ("home", "fingerprint") else None,
                    router=active_router,
                )
            return response
        except T.MediaCancelled:
            raise
        except T.MediaCleanupError:
            # Retained process/pipe ownership is containment, not a source
            # network error. Keep the exact object and its original cause.
            raise
        except T.MediaTransportError as error:
            if active_router is not None:
                record_source_exchange(
                    self._namespace,
                    self._source_id,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    ok=False,
                    status_code=_extract_http_status(error),
                    error=error,
                    router=active_router,
                )
            raise PublicSourceSessionError(str(error)) from error
        finally:
            self._lock.release()

    def close(self):
        self._closed.set()
        with self._lock:
            self._state, self._proxy, self._expires = [], None, 0.0


class NetEasePublicSession:
    """The fixed read-only public POST catalogue; no cookie or account state."""
    def __init__(
        self,
        *,
        router: SourceHealthRouter | None = None,
        namespace: str = "music",
        source_id: str = "netease_public",
    ):
        self._router = router
        self._namespace = namespace
        self._source_id = source_id

    def fetch(self, endpoint, params=None, *, cancel=None, timeout=25, proxy=None, router: SourceHealthRouter | None = None):
        params = {} if params is None else params
        _spec("netease_public", endpoint, params)
        deadline = time.monotonic() + T._timeout(timeout, 120)
        active_router = router if router is not None else self._router
        t0 = time.perf_counter()
        try:
            response, _state_value = _exchange("netease_public", endpoint, params, [], cancel, deadline, proxy)
            if active_router is not None:
                record_source_exchange(
                    self._namespace,
                    self._source_id,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    ok=True,
                    status_code=response.status,
                    payload=response.body,
                    router=active_router,
                )
            return response
        except T.MediaCancelled:
            raise
        except T.MediaCleanupError:
            # Callers must retain ownership and prohibit a fresh attempt.
            raise
        except T.MediaTransportError as error:
            if active_router is not None:
                record_source_exchange(
                    self._namespace,
                    self._source_id,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    ok=False,
                    status_code=_extract_http_status(error),
                    error=error,
                    router=active_router,
                )
            raise PublicSourceSessionError(str(error)) from error

    def close(self):
        return None


# ---------------------------------------------------------------------------
# Per-host HTTP Keep-Alive connection pool & SourceHealthRouter timing hooks
# ---------------------------------------------------------------------------

PUBLIC_POOL_CONNECTIONS: int = 24
PUBLIC_POOL_MAXSIZE: int = 48
MAX_POOLED_HOST_SESSIONS: int = 128
DEFAULT_PUBLIC_USER_AGENT: str = _BILI_AGENT

_HTTP_STATUS_IN_ERROR_RE = re.compile(r"HTTP(?:/\d(?:\.\d)?)?\s+(\d{3})\b", re.IGNORECASE)
_HOST_TOKEN_RE = re.compile(r"^[a-z0-9._:\[\]-]{1,253}$")

_PUBLIC_POOL_LOCK = threading.RLock()
_PUBLIC_HTTP_SESSIONS: OrderedDict[tuple[str, str], requests.Session] = OrderedDict()
_PUBLIC_POOL_GENERATION: int = 0


def _extract_http_status(error: BaseException | str | None) -> int:
    if error is None:
        return 0
    resp = getattr(error, "response", None)
    status = getattr(resp, "status_code", None)
    if isinstance(status, int) and 100 <= status <= 599:
        return status
    match = _HTTP_STATUS_IN_ERROR_RE.search(str(error))
    return int(match.group(1)) if match else 0


def normalize_public_pool_host(url_or_host: str | None = "") -> str:
    """Extract a credential-free, lowercase per-host key for Keep-Alive pooling."""
    raw = str(url_or_host or "").strip()
    if not raw:
        return "__shared__"
    candidate = raw if "://" in raw else f"https://{raw}"
    try:
        parts = urlsplit(candidate)
        host = (parts.hostname or "").strip().lower()
        port = parts.port
    except ValueError:
        return "__shared__"
    if not host:
        return "__shared__"
    bracket_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    default_ports = (80, 443, None)
    key = bracket_host if port in default_ports else f"{bracket_host}:{port}"
    return key if _HOST_TOKEN_RE.fullmatch(key) else "__shared__"


def _build_pooled_http_session(
    *,
    proxy: str | None = None,
    user_agent: str | None = None,
) -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    session.verify = True
    session.headers.update(
        {
            "User-Agent": user_agent or DEFAULT_PUBLIC_USER_AGENT,
            "Connection": "keep-alive",
        }
    )
    http_adapter = HTTPAdapter(
        pool_connections=PUBLIC_POOL_CONNECTIONS,
        pool_maxsize=PUBLIC_POOL_MAXSIZE,
    )
    https_adapter = HTTPAdapter(
        pool_connections=PUBLIC_POOL_CONNECTIONS,
        pool_maxsize=PUBLIC_POOL_MAXSIZE,
    )
    session.mount("http://", http_adapter)
    session.mount("https://", https_adapter)
    clean_proxy = str(proxy or "").strip()
    if clean_proxy:
        session.proxies = {"http": clean_proxy, "https": clean_proxy}
    return session


def get_public_http_session(
    url_or_host: str | None = "",
    *,
    proxy: str | None = None,
    user_agent: str | None = None,
) -> requests.Session:
    """Return a thread-safe per-host Keep-Alive :class:`requests.Session`."""
    host_key = normalize_public_pool_host(url_or_host)
    proxy_key = str(proxy or "").strip()
    cache_key = (host_key, proxy_key)
    evicted: requests.Session | None = None

    with _PUBLIC_POOL_LOCK:
        existing = _PUBLIC_HTTP_SESSIONS.get(cache_key)
        if existing is not None:
            _PUBLIC_HTTP_SESSIONS.move_to_end(cache_key)
            if user_agent and existing.headers.get("User-Agent") != user_agent:
                existing.headers["User-Agent"] = user_agent
            return existing
        session = _build_pooled_http_session(proxy=proxy_key or None, user_agent=user_agent)
        if len(_PUBLIC_HTTP_SESSIONS) >= MAX_POOLED_HOST_SESSIONS:
            _old_key, evicted = _PUBLIC_HTTP_SESSIONS.popitem(last=False)
        _PUBLIC_HTTP_SESSIONS[cache_key] = session

    if evicted is not None:
        try:
            evicted.close()
        except Exception:
            pass
    return session


public_http_session = get_public_http_session


def close_public_sessions() -> int:
    """Thread-safely drain and close all pooled public Keep-Alive HTTP sessions."""
    global _PUBLIC_POOL_GENERATION
    with _PUBLIC_POOL_LOCK:
        drained = list(_PUBLIC_HTTP_SESSIONS.values())
        _PUBLIC_HTTP_SESSIONS.clear()
        _PUBLIC_POOL_GENERATION += 1

    for session in drained:
        try:
            session.close()
        except Exception:
            pass
    return len(drained)


def public_session_pool_stats() -> dict[str, int]:
    """Return observable pool metrics for diagnostics and unit tests."""
    with _PUBLIC_POOL_LOCK:
        return {
            "active_host_pools": len(_PUBLIC_HTTP_SESSIONS),
            "pool_connections": PUBLIC_POOL_CONNECTIONS,
            "pool_maxsize": PUBLIC_POOL_MAXSIZE,
            "generation": _PUBLIC_POOL_GENERATION,
        }


def record_source_exchange(
    namespace: str,
    source_id: str,
    *,
    latency_ms: float,
    ok: bool = True,
    status_code: int = 200,
    payload: bytes | bytearray | memoryview | str | None = None,
    empty_payload: bool | None = None,
    error: BaseException | str | None = None,
    connection_refused: bool = False,
    router: SourceHealthRouter | None = None,
) -> dict[str, Any]:
    """Record a public source request outcome into :class:`SourceHealthRouter`."""
    from .source_health_router import is_empty_shell_payload, shared_source_router

    target_router = router if router is not None else shared_source_router()
    is_empty = bool(empty_payload) if empty_payload is not None else False
    if empty_payload is None and ok and payload is not None:
        is_empty = is_empty_shell_payload(payload)
    effective_ok = bool(ok and not is_empty)
    return target_router.record_outcome(
        namespace,
        source_id,
        ok=effective_ok,
        latency_ms=latency_ms,
        status_code=status_code,
        empty_payload=is_empty,
        error=error,
        connection_refused=connection_refused,
    )


class _SourceTimingAttempt:
    """Mutable outcome carrier yielded by :func:`track_source_timing`."""

    __slots__ = ("ok", "status_code", "payload", "empty_payload", "skip")

    def __init__(self) -> None:
        self.ok: bool = True
        self.status_code: int = 200
        self.payload: bytes | bytearray | memoryview | str | None = None
        self.empty_payload: bool | None = None
        self.skip: bool = False

    def mark_response(
        self,
        *,
        status_code: int = 200,
        payload: bytes | bytearray | memoryview | str | None = None,
        ok: bool | None = None,
        empty_payload: bool | None = None,
    ) -> None:
        self.status_code = int(status_code)
        self.payload = payload
        self.ok = (200 <= self.status_code < 400) if ok is None else bool(ok)
        self.empty_payload = empty_payload


@contextmanager
def track_source_timing(
    namespace: str | None = None,
    source_id: str | None = None,
    *,
    router: SourceHealthRouter | None = None,
    detect_empty_shell: bool = True,
):
    """Context manager measuring request latency and optionally reporting to ``SourceHealthRouter``."""
    attempt = _SourceTimingAttempt()
    ns = str(namespace or "").strip()
    sid = str(source_id or "").strip()
    if not ns or not sid:
        yield attempt
        return

    t0 = time.perf_counter()
    caught: BaseException | None = None
    try:
        yield attempt
    except BaseException as exc:
        caught = exc
        raise
    finally:
        if not attempt.skip and not isinstance(caught, (T.MediaCancelled, T.MediaCleanupError, KeyboardInterrupt, SystemExit)):
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if caught is not None:
                err_status = _extract_http_status(caught) or (attempt.status_code if not attempt.ok else 0)
                record_source_exchange(
                    ns,
                    sid,
                    latency_ms=elapsed_ms,
                    ok=False,
                    status_code=err_status,
                    empty_payload=False,
                    error=caught,
                    router=router,
                )
            else:
                explicit_empty = attempt.empty_payload if detect_empty_shell else bool(attempt.empty_payload)
                payload_arg = attempt.payload if detect_empty_shell else None
                record_source_exchange(
                    ns,
                    sid,
                    latency_ms=elapsed_ms,
                    ok=attempt.ok,
                    status_code=attempt.status_code,
                    payload=payload_arg,
                    empty_payload=explicit_empty,
                    router=router,
                )


def pooled_public_request(
    method: str,
    url: str,
    *,
    proxy: str | None = None,
    user_agent: str | None = None,
    timeout: float | tuple[float, float] = (3.0, 8.0),
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    data: Any = None,
    stream: bool = False,
    allow_redirects: bool = True,
    namespace: str | None = None,
    source_id: str | None = None,
    router: SourceHealthRouter | None = None,
    detect_empty_shell: bool = True,
) -> requests.Response:
    """Execute a Keep-Alive pooled HTTP request with optional ``SourceHealthRouter`` telemetry."""
    session = get_public_http_session(url, proxy=proxy)
    req_headers = dict(headers) if headers else None
    if user_agent:
        if req_headers is None:
            req_headers = {"User-Agent": user_agent}
        elif not any(str(k).lower() == "user-agent" for k in req_headers):
            req_headers["User-Agent"] = user_agent
    with track_source_timing(
        namespace,
        source_id,
        router=router,
        detect_empty_shell=(detect_empty_shell and not stream),
    ) as attempt:
        response = session.request(
            str(method or "GET").upper(),
            url,
            headers=req_headers,
            params=params,
            data=data,
            timeout=timeout,
            stream=stream,
            allow_redirects=allow_redirects,
        )
        attempt.mark_response(
            status_code=response.status_code,
            payload=None if stream else response.content,
        )
        return response
