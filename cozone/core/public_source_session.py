"""Fixed public-catalogue protocols, not an arbitrary authenticated HTTP client.

Only Bilibili's server-issued visitor state lives in RAM.  Account credentials,
browser profiles, caller headers, arbitrary URLs and persistent cookie files are
not inputs.  Every exchange uses the media transport's disposable owned worker.
"""
from __future__ import annotations

import base64
from email.utils import parsedate_to_datetime
from http.cookies import CookieError, SimpleCookie
import json
import re
import threading
import time
from urllib.parse import urlencode, urlsplit

from .. import __version__
from . import media_transport as T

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
    def __init__(self):
        self._state = []
        self._expires = 0.0
        self._proxy = None
        self._lock = threading.Lock()
        self._closed = threading.Event()

    def fetch(self, endpoint, params=None, *, cancel=None, timeout=25, proxy=None):
        params = {} if params is None else params
        _spec("bilibili", endpoint, params)
        deadline = time.monotonic() + T._timeout(timeout, 120)
        _check_proxy(proxy)
        upstream = cancel
        def canceled():
            return self._closed.is_set() or (upstream() if callable(upstream)
                                            else upstream.is_set() if upstream is not None else False)
        cancel = canceled
        while not self._lock.acquire(timeout=.05):
            T._check(cancel, deadline)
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
            return response
        except T.MediaCancelled:
            raise
        except T.MediaCleanupError:
            # Retained process/pipe ownership is containment, not a source
            # network error. Keep the exact object and its original cause.
            raise
        except T.MediaTransportError as error:
            raise PublicSourceSessionError(str(error)) from error
        finally:
            self._lock.release()

    def close(self):
        self._closed.set()
        with self._lock:
            self._state, self._proxy, self._expires = [], None, 0.0


class NetEasePublicSession:
    """The fixed read-only public POST catalogue; no cookie or account state."""
    def fetch(self, endpoint, params=None, *, cancel=None, timeout=25, proxy=None):
        params = {} if params is None else params
        _spec("netease_public", endpoint, params)
        deadline = time.monotonic() + T._timeout(timeout, 120)
        try:
            response, _state_value = _exchange("netease_public", endpoint, params, [], cancel, deadline, proxy)
            return response
        except T.MediaCancelled:
            raise
        except T.MediaCleanupError:
            # Callers must retain ownership and prohibit a fresh attempt.
            raise
        except T.MediaTransportError as error:
            raise PublicSourceSessionError(str(error)) from error

    def close(self):
        return None
