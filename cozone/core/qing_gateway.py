"""Anonymous QingTing PC music-gateway client.

The shipped QingMusicPC desktop application does not call the streaming
platforms directly for playback/download addresses. It asks its own gateway:

1. ``POST /gateway/ticket`` with a device identity, signed with the application
   HMAC key, returns a short-lived anonymous ticket.
2. ``POST /music/resolve-url`` with ``{source, rid, level}`` and that ticket
   returns a resolved public media address for the requested quality level.

This module reproduces that protocol with its own random device id and no
account, cookie or access token. It is an optional resolver: callers still
verify the returned bytes through the ordinary media transport, and a gateway
error must fall back to another resolver rather than fabricate a file.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import ssl
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (HTTPRedirectHandler, HTTPSHandler, ProxyHandler,
                            Request, build_opener)

APP_ID = "qingmusic-desktop"
SIGN_SECRET = "qm-gw-7c1f4e9a2b8d5360e1a7c4f9b2d8036c"
APP_VERSION = "1.0.3"
BASES = ("https://musicserver.haitangw.cc/v1", "https://qt.haitangw.net/v1")
MAX_BODY = 64 * 1024
DEFAULT_TIMEOUT = 12.0
# 直链缓存只保 60 秒：CDN 地址过期很快，播放失败重解析时还要能绕过它。
CACHE_TTL_S = 60
LEVELS = ("hires", "lossless", "exhigh", "standard")
_SHARED = {}
_SHARED_LOCK = threading.Lock()


def shared_gateway(proxy=None):
    """One anonymous ticket/session for all music providers in this process."""
    key = proxy or ""
    with _SHARED_LOCK:
        client = _SHARED.get(key)
        if client is None:
            client = _SHARED[key] = QingGateway(proxy=proxy)
        return client


class QingGatewayError(ValueError):
    """A bounded gateway failure with a user-readable reason."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def signed_headers(method, path, body, ticket="", *, timestamp=None, nonce=None):
    """Deterministic HMAC headers; exposed for a local signature contract test."""
    timestamp = str(int(time.time() * 1000) if timestamp is None else timestamp)
    nonce = secrets.token_hex(16) if nonce is None else nonce
    body_hash = hashlib.sha256(body).hexdigest()
    message = "\n".join((APP_ID, timestamp, nonce, str(method).upper(), path or "/", body_hash))
    signature = hmac.new(SIGN_SECRET.encode("ascii"), message.encode("utf-8"),
                         hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "QingMusicPC/" + APP_VERSION,
        "X-Qing-App-Id": APP_ID,
        "X-Qing-App-Version": APP_VERSION,
        "X-Qing-Device-Id": "",
        "X-Qing-Ts": timestamp,
        "X-Qing-Nonce": nonce,
        "X-Qing-Sign": signature,
    }
    if ticket:
        headers["Authorization"] = "Bearer " + ticket
    return headers


def _json(raw):
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        return None
    return value if isinstance(value, dict) else None


class QingGateway:
    """One process-local anonymous gateway session; construction never fetches."""

    def __init__(self, *, proxy=None, opener=None):
        if proxy is not None and (not isinstance(proxy, str) or len(proxy) > 2048):
            raise QingGatewayError("网关代理设置无效")
        self.proxy = (proxy or "").strip() or None
        if self.proxy and not self.proxy.lower().startswith(("http://", "https://")):
            # urllib cannot carry SOCKS here; the gateway then uses its direct
            # HTTPS connection rather than a silently broken proxy route.
            self.proxy = None
        self.device_id = secrets.token_hex(16)
        self._ticket = ""
        self._ticket_expiry = 0.0
        self._lock = threading.Lock()
        self._cache = {}
        self._opener = opener or self._build_opener(self.proxy)

    @staticmethod
    def _build_opener(proxy):
        handlers = [HTTPSHandler(context=QingGateway._ssl_context()), _NoRedirect()]
        if proxy:
            handlers.append(ProxyHandler({"http": proxy, "https": proxy}))
        # An explicit empty ProxyHandler would disable environment proxies; only
        # add one for a caller-provided proxy.
        return build_opener(*handlers)

    @staticmethod
    def _ssl_context():
        # The frozen build must not depend on OpenSSL's default CA path. certifi
        # is already bundled for the application's other HTTPS clients.
        try:
            import certifi
            return ssl.create_default_context(cafile=certifi.where())
        except Exception:
            return ssl.create_default_context()

    def _deadline(self, timeout):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 60:
            raise QingGatewayError("网关请求时间范围无效")
        return time.monotonic() + float(timeout)

    @staticmethod
    def _remaining(deadline, cancel):
        if cancel is not None and callable(cancel) and cancel():
            raise QingGatewayError("网关请求已取消")
        left = deadline - time.monotonic()
        if left <= 0:
            raise QingGatewayError("网关请求超时")
        return left

    def _post(self, base, path, payload, *, ticket, cancel, deadline):
        url = base + path
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        remaining = self._remaining(deadline, cancel)
        # The signature covers the full request path, including the /v1 prefix;
        # it is not the gateway-relative "/gateway/ticket" segment.
        signed_path = urlsplit(url).path or "/"
        headers = signed_headers("POST", signed_path, body, ticket)
        headers["X-Qing-Device-Id"] = self.device_id
        request = Request(url, data=body, headers=headers, method="POST")
        try:
            response = self._opener.open(request, timeout=remaining)
        except HTTPError as error:
            raw = b""
            try:
                raw = error.read(MAX_BODY)
            except OSError:
                pass
            value = _json(raw)
            if isinstance(value, dict):
                return error.code, value
            return error.code, {}
        except (URLError, OSError, ssl.SSLError, TimeoutError) as error:
            raise QingGatewayError("无法连接青听音乐网关（%s）" % type(error).__name__) from None
        try:
            raw = response.read(MAX_BODY + 1)
        finally:
            response.close()
        if len(raw) > MAX_BODY:
            raise QingGatewayError("青听音乐网关响应超过大小上限")
        self._remaining(deadline, cancel)
        value = _json(raw)
        if value is None:
            raise QingGatewayError("青听音乐网关返回的数据无法解析")
        return getattr(response, "status", 200), value

    def _refresh_ticket(self, *, cancel, deadline):
        payload = {"deviceId": self.device_id, "appVersion": APP_VERSION, "platform": "win32"}
        last = None
        for base in BASES:
            try:
                status, value = self._post(base, "/gateway/ticket", payload, ticket="",
                                           cancel=cancel, deadline=deadline)
            except QingGatewayError as error:
                last = error
                continue
            ticket = value.get("ticket") if isinstance(value, dict) else None
            expires = value.get("expiresAt") if isinstance(value, dict) else None
            if status in (200, 201) and isinstance(ticket, str) and ticket:
                self._ticket = ticket
                self._ticket_expiry = (expires / 1000 if isinstance(expires, (int, float)) and expires > 0
                                       else time.time() + 3600)
                return ticket
            last = QingGatewayError("青听音乐网关未发放访问券")
        raise last or QingGatewayError("青听音乐网关未发放访问券")

    def ticket(self, *, cancel=None, deadline):
        with self._lock:
            if self._ticket and time.time() < self._ticket_expiry - 60:
                return self._ticket
            return self._refresh_ticket(cancel=cancel, deadline=deadline)

    def invalidate(self, source, rid, level=None):
        """丢弃缓存的解析结果；``level`` 为 None 时清掉该曲目全部档位。"""
        with self._lock:
            if level is None:
                for key in [key for key in self._cache if key[0] == source and key[1] == rid]:
                    self._cache.pop(key, None)
            else:
                self._cache.pop((source, rid, level), None)

    def resolve(self, source, rid, level, *, cancel=None, timeout=DEFAULT_TIMEOUT, fresh=False):
        """Return the gateway's ``data`` object for one quality level.

        ``fresh=True`` 绕过（并清掉）缓存，强制向网关重新解析；播放地址失效
        后的重解析用它，避免把同一个过期直链再交给播放器。
        """
        if source not in ("wy", "kw", "qq", "kg", "mg", "bili"):
            raise QingGatewayError("该来源没有音乐网关线路")
        if not isinstance(rid, str) or not rid or len(rid) > 256 or not rid.isascii():
            raise QingGatewayError("歌曲标识无效")
        if level not in LEVELS and level not in ("jymaster", "atmos", "sky", "clear", "sur"):
            raise QingGatewayError("音质档位无效")
        deadline = self._deadline(timeout)
        cache_key = (source, rid, level)
        if fresh:
            self.invalidate(source, rid, level)
        else:
            with self._lock:
                cached = self._cache.get(cache_key)
            if cached is not None and cached[0] > time.time():
                return cached[1]
        payload = {"source": source, "rid": rid, "level": level}
        last = None
        for _attempt in range(2):
            ticket = self.ticket(cancel=cancel, deadline=deadline)
            for base in BASES:
                try:
                    status, value = self._post(base, "/music/resolve-url", payload, ticket=ticket,
                                               cancel=cancel, deadline=deadline)
                except QingGatewayError as error:
                    last = error
                    continue
                code = value.get("code")
                if status in (200, 201) and code in (0, "0"):
                    data = value.get("data")
                    if not isinstance(data, dict) or not isinstance(data.get("url"), str):
                        raise QingGatewayError("青听音乐网关没有返回播放地址")
                    with self._lock:
                        if len(self._cache) > 512:
                            self._cache.clear()
                        self._cache[cache_key] = (time.time() + CACHE_TTL_S, data)
                    return data
                if status in (401, 403) or code in ("APP_UPGRADE_REQUIRED", "TICKET_EXPIRED"):
                    last = QingGatewayError("青听音乐网关访问券已失效")
                    with self._lock:
                        self._ticket = ""
                    break
                if code == "UPSTREAM_NO_RESOURCE":
                    raise QingGatewayError("该曲目在青听音乐网关没有可用完整文件")
                if status >= 500 or code in ("NETWORK_UNREACHABLE", "UPSTREAM_TIMEOUT",
                                             "UPSTREAM_NETWORK_ERROR", "UPSTREAM_UNAVAILABLE"):
                    last = QingGatewayError("青听音乐网关暂时不可用")
                    continue
                message = value.get("message")
                raise QingGatewayError(str(message)[:120] if isinstance(message, str) and message
                                       else "青听音乐网关解析失败")
            else:
                continue
            continue
        raise last or QingGatewayError("青听音乐网关解析失败")


__all__ = ["APP_ID", "BASES", "CACHE_TTL_S", "LEVELS", "QingGateway", "QingGatewayError", "shared_gateway",
           "signed_headers"]
