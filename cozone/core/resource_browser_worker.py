"""Owned QtWebEngine helper and authenticated, DNS-pinned forward proxy.

Never imported by GUI code for Qt side effects. worker_main reads one bounded request
before importing Qt. It sets all six profile/temp variables afresh first. Only its
parent's strict Job may run Chromium. No upstream proxy environment is consulted.
"""
from __future__ import annotations

import base64
import hmac
import json
import math
import os
from pathlib import Path
import secrets
import select
import socket
import threading
import time
from urllib.parse import urlsplit, urlunsplit

from . import resource_browser as B
from .resource_transport import ResourceFetchError, _origins, _proxy, _resolve, _url

HEADER_LIMIT = 32768
LINE_LIMIT = 8192
IO_TIMEOUT = 2.0
QUIET_SECONDS = .7
MIN_RENDER_SECONDS = 1.0


def _chromium_flags(port):
    # Replace, don't append to, inherited flags. <-loopback> removes Chromium's
    # implicit loopback bypass; no DIRECT fallback/PAC/system proxy is configured.
    return " ".join((
        f"--proxy-server=http://127.0.0.1:{port}", "--proxy-bypass-list=<-loopback>",
        '--host-resolver-rules="MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"',
        "--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--disable-background-networking", "--disable-component-update", "--disable-sync",
        "--disable-background-timer-throttling",
        "--no-first-run", "--disable-extensions", "--disable-gpu", "--disable-breakpad",
        "--disable-features=DnsOverHttps,UseDnsHttpsSvcbAlpn,WebTransport,WebBluetooth,WebUSB,WebSerial",
    ))


class _ForwardProxy:
    """One request per authenticated HTTP connection, or a checked CONNECT tunnel.

    Every dial uses the already validated numeric sockaddr, never the hostname.
    An optional selected Mihomo HTTP endpoint receives CONNECT numeric-IP:port for
    BOTH cleartext and TLS requests; its credentials only appear on that CONNECT.
    TLS is end-to-end Chromium -> origin (original Host/SNI/certificate checks).
    """

    def __init__(self, origins, deadline, *, allow_loopback=False, proxy_url=None):
        self.origins = frozenset(origins)
        self.deadline = deadline
        self.allow_loopback = allow_loopback
        self.upstream = _proxy(proxy_url)
        self.username, self.password = "og-resource", secrets.token_urlsafe(32)
        self.authorization = "Basic " + base64.b64encode(
            (self.username + ":" + self.password).encode("ascii")).decode("ascii")
        self.lock = threading.RLock()
        self.stopped = threading.Event()
        self.sockets = set()
        self.threads = []
        self.error = ""
        self.wire_bytes = self.active = self.requests = self.accepted = self.active_http = self.logical_requests = 0
        self.last_activity = time.monotonic()
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # No SO_REUSEADDR on Windows: another process must not share the listener.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(B.MAX_CONNECTIONS)
        self.listener.settimeout(.1)
        self.port = self.listener.getsockname()[1]
        self.probe_url = f"http://127.0.0.1:{self.port}/_og_route_{secrets.token_hex(24)}"
        self.probed = False
        self.accept_thread = threading.Thread(target=self._accept, name="browser-proxy", daemon=True)

    def start(self):
        self.accept_thread.start()
        return self

    def fail(self, message):
        with self.lock:
            if not self.error:
                self.error = message

    def check(self):
        if self.stopped.is_set() or time.monotonic() >= self.deadline:
            raise ResourceFetchError("动态浏览器代理超过总时限或已关闭")
        if self.error:
            raise ResourceFetchError(self.error)

    def account(self, amount):
        with self.lock:
            self.wire_bytes += amount
            self.last_activity = time.monotonic()
            if self.wire_bytes > B.MAX_WIRE_BYTES:
                self.fail("动态浏览器代理传输字节超过总预算（HTTPS为TLS密文）")
                raise ResourceFetchError(self.error)

    def note_request(self):
        # CONNECT is opaque; a TLS/HTTP2 tunnel can carry many logical requests.
        # The Qt interceptor accounts each one before Chromium sends its bytes.
        with self.lock:
            self.check()
            self.logical_requests += 1
            self.last_activity = time.monotonic()
            if self.logical_requests > B.MAX_REQUESTS:
                self.fail("动态浏览器逻辑请求总数超过上限")
                raise ResourceFetchError(self.error)

    def quiet(self):
        # Idle CONNECT sockets may remain open for keepalive/HTTP2. No traffic is
        # different from no open tunnels; the DOM observer is checked separately.
        with self.lock:
            return not self.active_http and time.monotonic() - self.last_activity >= QUIET_SECONDS

    def _track(self, sock):
        with self.lock:
            if self.stopped.is_set():
                sock.close()
                raise ResourceFetchError("动态浏览器代理已关闭")
            self.sockets.add(sock)
        return sock

    def _close(self, sock):
        with self.lock:
            self.sockets.discard(sock)
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()

    def _accept(self):
        while not self.stopped.is_set():
            try:
                client, address = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with self.lock:
                self.accepted += 1
                if (address[0] != "127.0.0.1" or self.active >= B.MAX_CONNECTIONS
                        or self.accepted > B.MAX_REQUESTS * 2 + B.MAX_CONNECTIONS):
                    client.close()
                    self.fail("动态浏览器代理并发连接超过上限")
                    continue
                self.active += 1
                self.sockets.add(client)
                thread = threading.Thread(target=self._serve, args=(client,), name="browser-forward", daemon=True)
                self.threads.append(thread)
                thread.start()

    def _read_header(self, sock, *, count_wire=False):
        data = bytearray()
        # A byte-at-a-time bounded header avoids consuming any TLS/body bytes.
        while not data.endswith(b"\r\n\r\n"):
            self.check()
            chunk = sock.recv(1)
            if not chunk:
                if not data:
                    return None
                raise ResourceFetchError("代理请求头不完整")
            if count_wire:
                self.account(len(chunk))
            data.extend(chunk)
            if len(data) > HEADER_LIMIT:
                raise ResourceFetchError("动态浏览器代理请求头超过上限")
        lines = bytes(data[:-4]).split(b"\r\n")
        if any(len(line) > LINE_LIMIT or b"\x00" in line for line in lines):
            raise ResourceFetchError("动态浏览器代理请求头行无效")
        try:
            first = lines[0].decode("ascii")
            headers = {}
            for line in lines[1:]:
                name, value = line.decode("latin-1").split(":", 1)
                if (not name or not all(c.isascii() and (c.isalnum() or c == "-") for c in name)
                        or any(ord(c) < 32 and c != "\t" for c in value)):
                    raise ValueError()
                name = name.lower()
                if name in headers:
                    raise ValueError()
                headers[name] = value.strip()
            return first, headers
        except (ValueError, UnicodeError):
            raise ResourceFetchError("动态浏览器代理请求头有歧义") from None

    def _dial(self, addresses):
        for family, kind, proto, address in addresses:
            self.check()
            sock = self._track(socket.socket(family, kind, proto))
            try:
                sock.settimeout(min(IO_TIMEOUT, max(.01, self.deadline - time.monotonic())))
                sock.connect(address)  # numeric IP ONLY: DNS cannot be rebound at connect
                return sock
            except OSError:
                self._close(sock)
        raise ResourceFetchError("动态浏览器无法连接经检数字目标")

    def _destination(self, host, port):
        addresses = _resolve(host, port, self.allow_loopback)
        self.check()
        if not self.upstream:
            return self._dial(addresses)
        upstream = self._dial(self.upstream["addresses"])
        try:
            numeric = addresses[0][3][0]
            authority = f"[{numeric}]:{port}" if ":" in numeric else f"{numeric}:{port}"
            auth = self.upstream["authorization"]
            request = f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n"
            if auth:
                request += f"Proxy-Authorization: {auth}\r\n"
            request += "\r\n"
            self.account(len(request.encode("ascii")))
            upstream.sendall(request.encode("ascii"))
            header = self._read_header(upstream, count_wire=True)
            if not header or header[0].split(" ", 2)[:2] != ["HTTP/1.1", "200"]:
                raise ResourceFetchError("所选本机代理拒绝经检数字目标 CONNECT")
            return upstream
        except BaseException:
            self._close(upstream)
            raise

    def _relay(self, client, remote, *, tunnel):
        client.setblocking(False)
        remote.setblocking(False)
        pending = {client: bytearray(), remote: bytearray()}
        reading = {client, remote} if tunnel else {remote}
        while reading or any(pending.values()):
            self.check()
            readers = [s for s in reading if len(pending[remote if s is client else client]) < 65536]
            writers = [s for s, data in pending.items() if data]
            ready_r, ready_w, errors = select.select(readers, writers, [client, remote], .05)
            if errors:
                return
            for source in ready_r:
                try:
                    data = source.recv(16384)
                except BlockingIOError:
                    continue
                if not data:
                    reading.discard(source)
                    # No more origin data: flush bytes already received then end.
                    if source is remote:
                        reading.clear()
                    continue
                self.account(len(data))
                dest = remote if source is client else client
                pending[dest].extend(data)
            for dest in ready_w:
                try:
                    sent = dest.send(pending[dest])
                except BlockingIOError:
                    continue
                if sent <= 0:
                    return
                del pending[dest][:sent]
            if not tunnel and not reading and not any(pending.values()):
                return

    def _serve(self, client):
        remote = None
        authenticated = False
        http_request = False
        try:
            client.settimeout(min(IO_TIMEOUT, max(.01, self.deadline - time.monotonic())))
            header = self._read_header(client)
            if header is None:
                return  # Chromium may preconnect without sending a request
            first, headers = header
            auth = headers.pop("proxy-authorization", "")
            if not hmac.compare_digest(auth.encode("latin-1"), self.authorization.encode("ascii")):
                client.sendall(b'HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm="COZONE-resource"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                return
            authenticated = True
            method, target, version = first.split(" ")
            if version != "HTTP/1.1" or method not in ("GET", "HEAD", "CONNECT"):
                raise ResourceFetchError("动态资源浏览器仅允许 GET/HEAD/CONNECT，拒绝上传或协议升级")
            if "transfer-encoding" in headers or headers.get("content-length", "0") != "0" or "upgrade" in headers:
                raise ResourceFetchError("动态浏览器拒绝请求正文或协议升级")
            if method == "GET" and target == self.probe_url:
                # A bypassed origin-form GET /_og_route_... CANNOT pass this.
                # No DNS/dial is performed for this owned bootstrap document.
                self.probed = True
                response = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 29\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n<title>proxy-route-ok</title>"
                self.account(len(response))
                client.sendall(response)
                return
            if method == "CONNECT":
                normalized, scheme, host, port, origin = _url("https://" + target + "/")
                authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
                if target.lower() != authority:
                    raise ResourceFetchError("动态浏览器 CONNECT authority 无效")
            else:
                normalized, scheme, host, port, origin = _url(target)
                if scheme != "http":
                    raise ResourceFetchError("HTTPS必须使用CONNECT")
                if headers.get("host", "").lower() != urlsplit(normalized).netloc:
                    raise ResourceFetchError("动态浏览器代理 Host 与目标不一致")
            if origin not in self.origins:
                raise ResourceFetchError("动态浏览器请求不在明确 origin 白名单内")
            with self.lock:
                self.requests += 1
                if self.requests > B.MAX_REQUESTS:
                    raise ResourceFetchError("动态浏览器请求总数超过上限")
                if method != "CONNECT":
                    self.active_http += 1
                    http_request = True
            remote = self._destination(host, port)
            if method == "CONNECT":
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                # Origin receives neither local proxy auth nor account/referrer headers.
                for name in ("cookie", "authorization", "proxy-connection", "connection", "referer"):
                    headers.pop(name, None)
                headers["connection"] = "close"
                parts = urlsplit(normalized)
                request = f"{method} {urlunsplit(('', '', parts.path, parts.query, ''))} HTTP/1.1\r\n"
                request += "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
                encoded = request.encode("latin-1")
                self.account(len(encoded))
                remote.sendall(encoded)
            self._relay(client, remote, tunnel=method == "CONNECT")
        except ResourceFetchError as exc:
            if not self.stopped.is_set():
                self.fail(str(exc))
        except (OSError, ValueError, UnicodeError):
            # Unused Chromium preconnects may close without authenticating. Once
            # authenticated, a forwarding/parser exception must not become success
            # just because page JS catches its rejected fetch promise.
            if authenticated and not self.stopped.is_set():
                self.fail("动态浏览器代理连接/隧道读写或请求解析异常")
        finally:
            if remote is not None:
                self._close(remote)
            self._close(client)
            with self.lock:
                self.active -= 1
                if http_request:
                    self.active_http -= 1

    def close(self):
        self.stopped.set()
        self.listener.close()
        with self.lock:
            sockets = list(self.sockets)
        for sock in sockets:
            self._close(sock)
        self.accept_thread.join(2)
        for thread in self.threads:
            thread.join(.1)
        if self.accept_thread.is_alive() or any(t.is_alive() for t in self.threads):
            raise ResourceFetchError("动态浏览器代理连接线程未退出")


def _prepare_qt_environment(root, port):
    # Qt must be absent before these mutations, including when main dispatches a
    # frozen worker. A Qt-preloaded entrypoint fails closed rather than using it.
    import sys
    if any(name.startswith("PySide6.Qt") for name in sys.modules):
        raise ResourceFetchError("动态浏览器隔离必须在导入 Qt 前建立")
    env = B._environment(root)
    for key in list(os.environ):
        upper = key.upper()
        if upper.startswith(("QTWEBENGINE", "CHROME", "CHROMIUM")) or upper in {
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSLKEYLOGFILE", "QT_LOGGING_RULES"
        }:
            os.environ.pop(key, None)
    os.environ.update(env)
    for key in B._ENV_KEYS:
        os.environ[key] = str(root)
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = _chromium_flags(port)
    if getattr(sys, "frozen", False):
        # The runtime hook defers this QtCore import until the worker's Job,
        # fresh profile and Chromium configuration are established.
        from _pyi_rth_utils import qt as qt_rth_utils

        qt_rth_utils.create_embedded_qt_conf("PySide6", str(Path(sys._MEIPASS, "PySide6")))


# Isolated-world DOM measurement: code authored by the page cannot redefine our
# globals. The UTF-8 cap is checked before toHtml/IPC transfer, then again in Python.
_OBSERVER = """
(() => {
  globalThis.__ogLastMutation = performance.now();
  const observer = new MutationObserver(() => { globalThis.__ogLastMutation = performance.now(); });
  observer.observe(document, {subtree:true, childList:true, attributes:true, characterData:true});
})();
"""


def _render(request, root, proxy):
    _prepare_qt_environment(root, proxy.port)
    try:
        from PySide6.QtCore import QTimer, QUrl
        from PySide6.QtWidgets import QApplication
        from PySide6.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile, QWebEngineScript,
                                            QWebEngineSettings, QWebEngineUrlRequestInterceptor, QWebEngineLoadingInfo,
                                            QWebEnginePermission)
    except (ImportError, OSError):
        raise ResourceFetchError("full 动态资源浏览器缺少可用 QtWebEngine 库") from None

    app = QApplication(["COZONE-resource-browser"])
    app.setQuitOnLastWindowClosed(False)
    # Chromium's explicit fixed-proxy flags are authoritative. Installing Qt's
    # QNetworkProxy here would replace that config and reintroduce its implicit
    # loopback bypass, ignoring --proxy-bypass-list=<-loopback>.
    profile = QWebEngineProfile()  # unnamed => off-the-record, independent of default profile
    if not profile.isOffTheRecord():
        raise ResourceFetchError("动态浏览器无法建立 off-record profile")
    profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.MemoryHttpCache)
    profile.setHttpCacheMaximumSize(4 * 1024 * 1024)
    profile.setPersistentCookiesPolicy(QWebEngineProfile.PersistentCookiesPolicy.NoPersistentCookies)
    profile.setPersistentPermissionsPolicy(QWebEngineProfile.PersistentPermissionsPolicy.StoreInMemory)
    profile.setDownloadPath(str(root))
    profile.setCachePath(str(Path(root, "cache")))
    profile.setPersistentStoragePath(str(Path(root, "storage")))
    profile.cookieStore().setCookieFilter(lambda _: False)
    origins = frozenset(request["allowed_origins"])
    for origin in origins:
        for permission_type in QWebEnginePermission.PermissionType:
            permission = profile.queryPermission(QUrl(origin), permission_type)
            if permission.isValid():
                permission.deny()
    state = {"error": "", "body": None, "loaded": None, "pending": False, "url": request["url"],
             "status": None, "phase": "probe", "generation": 0}

    def fail(message):
        if not state["error"]:
            state["error"] = message
        app.quit()

    def allowed(qurl):
        try:
            text = qurl.toString(QUrl.ComponentFormattingOption.FullyEncoded)
            if state["phase"] == "probe" and text == proxy.probe_url:
                return True
            return _url(text)[4] in origins
        except ResourceFetchError:
            return False

    class Interceptor(QWebEngineUrlRequestInterceptor):
        def interceptRequest(self, info):
            if not allowed(info.requestUrl()) or bytes(info.requestMethod()) not in (b"GET", b"HEAD"):
                info.block(True)
                proxy.fail("动态浏览器请求 scheme/origin/方法 被安全策略阻断")
                return
            if info.requestUrl().toString(QUrl.ComponentFormattingOption.FullyEncoded) != proxy.probe_url:
                try:
                    proxy.note_request()
                except ResourceFetchError:
                    info.block(True)
                    return
            # Qt's cookie filter also covers HTTPS/JS. Empty sensitive headers are
            # defense in depth (the forward proxy additionally strips HTTP ones).
            for header in (b"Cookie", b"Authorization"):
                info.setHttpHeader(header, b"")

    class Page(QWebEnginePage):
        def acceptNavigationRequest(self, url, nav_type, main_frame):
            if not allowed(url):
                fail("动态浏览器拒绝白名单外或 file/data 顶层/框架导航")
                return False
            if main_frame:
                # Same-origin JS navigations are new documents too. An old DOM
                # callback must never be paired with the next URL/status.
                state["generation"] += 1
                state["loaded"], state["status"], state["pending"] = None, None, False
                state["url"] = url.toString(QUrl.ComponentFormattingOption.FullyEncoded)
            return True

        def createWindow(self, _kind):
            fail("动态浏览器拒绝新窗口")
            return None

        def javaScriptConsoleMessage(self, *_args):
            pass  # page text cannot contaminate the bounded JSON stdout protocol

        def chooseFiles(self, *_args):
            fail("动态浏览器拒绝文件选择")
            return []

    interceptor = Interceptor(profile)
    profile.setUrlRequestInterceptor(interceptor)
    page = Page(profile)
    # No QWebEngineView/native window is created. Offscreen Chromium can still
    # report this page hidden despite setVisible(True); the isolated helper's
    # timer-throttling flag prevents background coalescing of short JS timers.
    # Wall-clock, request, wire and Job memory/process limits still apply.
    page.setVisible(True)
    settings = page.settings()
    for name in ("AutoLoadImages", "JavascriptCanOpenWindows", "JavascriptCanAccessClipboard", "JavascriptCanPaste",
                 "LocalStorageEnabled", "LocalContentCanAccessRemoteUrls", "LocalContentCanAccessFileUrls",
                 "HyperlinkAuditingEnabled", "ErrorPageEnabled", "PluginsEnabled", "FullScreenSupportEnabled",
                 "ScreenCaptureEnabled", "WebGLEnabled", "Accelerated2dCanvasEnabled", "AutoLoadIconsForPage",
                 "TouchIconsEnabled", "AllowRunningInsecureContent", "AllowGeolocationOnInsecureOrigins",
                 "AllowWindowActivationFromJavaScript", "DnsPrefetchEnabled", "PdfViewerEnabled", "NavigateOnDropEnabled"):
        settings.setAttribute(getattr(QWebEngineSettings.WebAttribute, name), False)
    settings.setAttribute(QWebEngineSettings.WebAttribute.WebRTCPublicInterfacesOnly, True)
    settings.setUnknownUrlSchemePolicy(QWebEngineSettings.UnknownUrlSchemePolicy.DisallowUnknownUrlSchemes)

    def denied_download(download):
        download.cancel()
        fail("动态浏览器拒绝下载")

    def denied_certificate(error):
        error.rejectCertificate()
        fail("动态浏览器 TLS 证书验证失败")

    def auth_proxy(_url, authenticator, host):
        if host != "127.0.0.1":
            fail("动态浏览器拒绝未知代理认证")
            return
        authenticator.setUser(proxy.username)
        authenticator.setPassword(proxy.password)

    def denied_auth(*_args):
        fail("动态浏览器拒绝站点账号认证")

    def denied_permission(permission):
        permission.deny()
        # Some pages probe a capability and handle rejection. Denial is real;
        # unlike a transport violation, asking alone does not invalidate HTML.

    page.proxyAuthenticationRequired.connect(auth_proxy)
    page.authenticationRequired.connect(denied_auth)
    page.permissionRequested.connect(denied_permission)
    page.featurePermissionRequested.connect(lambda origin, feature: page.setFeaturePermission(
        origin, feature, QWebEnginePage.PermissionPolicy.PermissionDeniedByUser))
    page.certificateError.connect(denied_certificate)
    page.newWindowRequested.connect(lambda _: fail("动态浏览器拒绝新窗口"))
    page.renderProcessTerminated.connect(lambda *_: fail("动态浏览器渲染进程异常退出"))
    profile.downloadRequested.connect(denied_download)

    observer = QWebEngineScript()
    observer.setName("COZONE-bounded-snapshot")
    observer.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
    observer.setWorldId(QWebEngineScript.ScriptWorldId.ApplicationWorld)
    observer.setRunsOnSubFrames(False)
    observer.setSourceCode(_OBSERVER)
    page.scripts().insert(observer)

    def loaded(ok):
        if not ok:
            QTimer.singleShot(0, lambda: fail("动态浏览器页面加载/TLS/HTTP失败"))
        elif state["phase"] == "probe":
            if not proxy.probed or page.url().toString() != proxy.probe_url:
                fail("Chromium 未证明经过认证 loopback 代理，资源访问失败关闭")
                return
            state["phase"] = "source"
            state["status"] = None
            QTimer.singleShot(0, lambda: page.load(QUrl(request["url"])))
        else:
            state["loaded"] = time.monotonic()

    def loading(info):
        if info.url().toString() == proxy.probe_url:
            return
        if info.url().toString(QUrl.ComponentFormattingOption.FullyEncoded) != state["url"]:
            return  # response information from a superseded main-document load
        # Qt uses errorCode for successful HTTP status too, when the domain is
        # HttpStatusCodeDomain. Never confuse a successful 200 with an error.
        code = info.errorCode()
        if info.errorDomain() == QWebEngineLoadingInfo.ErrorDomain.HttpStatusCodeDomain:
            if 200 <= code < 300 and not info.isErrorPage():
                state["status"] = code
            else:
                fail(f"动态浏览器 HTTP 响应失败（code={code}）")
        elif info.isErrorPage() or code:
            fail(f"动态浏览器导航响应失败（HTTP/TLS/网络，code={code}）")

    page.loadFinished.connect(loaded)
    page.loadingChanged.connect(loading)
    script = """(() => {
      const element = document.documentElement;
      if (!element) return JSON.stringify({error:'empty'});
      const html = '<!DOCTYPE html>\\n' + element.outerHTML;
      if (html.length > LIMIT) return JSON.stringify({error:'oversize'});
      const bytes = new TextEncoder().encode(html).length;
      if (bytes > LIMIT) return JSON.stringify({error:'oversize'});
      return JSON.stringify({html:html, quiet:performance.now()-globalThis.__ogLastMutation});
    })()""".replace("LIMIT", str(B.MAX_HTML_BYTES))

    def snapshot(value, generation, url):
        if (generation != state["generation"] or url != state["url"]
                or page.url().toString(QUrl.ComponentFormattingOption.FullyEncoded) != url):
            return
        state["pending"] = False
        if state["error"] or state["loaded"] is None or state["status"] is None:
            return
        try:
            if not isinstance(value, str) or len(value) > B.MAX_IPC_BYTES:
                raise ValueError()
            result = json.loads(value)
            if result.get("error") == "oversize":
                fail("动态浏览器渲染 HTML 超过 UTF-8 字节上限")
                return
            if result.get("error") or not isinstance(result.get("html"), str):
                raise ValueError()
            body = result["html"].encode("utf-8")
            if len(body) > B.MAX_HTML_BYTES:
                fail("动态浏览器 HTML IPC 超过上限")
                return
            if result.get("quiet", 0) < QUIET_SECONDS * 1000 or not proxy.quiet():
                return
            if not allowed(page.url()):
                fail("动态浏览器最终 URL 不在 origin 白名单内")
                return
            state["body"], state["url"] = body, page.url().toString(QUrl.ComponentFormattingOption.FullyEncoded)
            app.quit()
        except (ValueError, TypeError, UnicodeError):
            fail("动态浏览器 DOM 测量/IPC 失败")

    def tick():
        if proxy.error:
            fail(proxy.error)
        elif time.monotonic() >= proxy.deadline:
            fail("动态浏览器超过总时限")
        elif state["loaded"] is not None and time.monotonic() - state["loaded"] >= MIN_RENDER_SECONDS and not state["pending"]:
            state["pending"] = True
            generation, url = state["generation"], state["url"]
            page.runJavaScript(script, QWebEngineScript.ScriptWorldId.ApplicationWorld,
                               lambda value, g=generation, u=url: snapshot(value, g, u))

    timer = QTimer()
    timer.setInterval(80)
    timer.timeout.connect(tick)
    timer.start()
    page.load(QUrl(proxy.probe_url))
    app.exec()
    timer.stop()
    page.triggerAction(QWebEnginePage.WebAction.Stop)
    page.deleteLater()
    app.processEvents()
    # Parent always kills/reaps the complete Job after JSON delivery; relying on
    # Qt destructor order to tear down Chromium here is deliberately unnecessary.
    if state["error"] or proxy.error:
        raise ResourceFetchError(state["error"] or proxy.error)
    if state["body"] is None:
        raise ResourceFetchError("动态浏览器退出但没有完整 DOM 快照")
    if state["status"] is None:
        raise ResourceFetchError("当前 Qt 未提供可验证 HTTP 成功状态，失败关闭")
    return {"ok": True, "url": state["url"], "status": state["status"],
            "body": base64.b64encode(state["body"]).decode("ascii"), "wire_bytes": proxy.wire_bytes}


def worker_main() -> int:
    import sys
    import tempfile
    proxy = None
    response = None
    try:
        raw = sys.stdin.buffer.read(B.MAX_REQUEST_BYTES + 1)
        if len(raw) > B.MAX_REQUEST_BYTES:
            raise ResourceFetchError("动态浏览器输入超过上限")
        request = json.loads(raw)
        if not isinstance(request, dict):
            raise ResourceFetchError("动态浏览器请求无效")
        B._full_available()
        B._OwnedJob.verify_current(request.get("_job_name"))
        normalized = _url(request["url"])
        request["url"] = normalized[0]
        request["allowed_origins"] = tuple(sorted(_origins(request["allowed_origins"], normalized[4])))
        if type(request["allow_loopback"]) is not bool:
            raise ResourceFetchError("动态浏览器loopback选项无效")
        timeout = request["timeout"]
        if isinstance(timeout, bool) or not isinstance(timeout, (float, int)) or not math.isfinite(timeout) or not 0 < timeout <= B.TOTAL_TIMEOUT:
            raise ResourceFetchError("动态浏览器总时限无效")
        deadline = time.monotonic() + timeout
        # No Qt import before all six values point to this brand-new directory.
        # The parent's outer TemporaryDirectory owns this subdirectory and removes
        # it only AFTER all Chromium processes have been terminated and reaped.
        root = tempfile.mkdtemp(prefix="browser_profile_")
        proxy = _ForwardProxy(request["allowed_origins"], deadline,
                              allow_loopback=request["allow_loopback"], proxy_url=request.get("proxy_url"))
        proxy.start()
        try:
            response = _render(request, root, proxy)
        finally:
            proxy.close()
        if proxy.error:
            raise ResourceFetchError(proxy.error)
        response["wire_bytes"] = proxy.wire_bytes
        proxy = None
    except Exception as exc:
        message = str(exc)[:300] if isinstance(exc, ResourceFetchError) else "动态浏览器 helper 初始化或执行异常"
        response = {"ok": False, "error": message}
    try:
        encoded = json.dumps(response, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        if len(encoded) > B.MAX_IPC_BYTES:
            encoded = b'{"ok":false,"error":"browser IPC budget exceeded"}'
            response = {"ok": False}
        sys.stdout.buffer.write(encoded)
        sys.stdout.buffer.flush()
        return 0 if response.get("ok") else 1
    except (OSError, ValueError):
        return 1


if __name__ == "__main__":
    raise SystemExit(worker_main())
