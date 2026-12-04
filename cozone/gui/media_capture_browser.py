"""Explicit, disposable WebEngine media observation, separate from resource search.

The request interceptor observes requests, not response bodies.  Page scripts add
bounded DOM and readable fetch/XHR facts.  Neither layer promises a working media
download.  This widget never attaches to a browser profile or reads its cookies.

WebEngine is imported only when an explicit navigation first needs it.  The full
application already imports it before QApplication; the lite build can import
this module and keep using static discovery.
"""
from __future__ import annotations

import base64
import importlib.util
import ipaddress
import json
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit, urlunsplit
import weakref

from PySide6.QtCore import QEventLoop, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

MAX_CANDIDATES = 512
MAX_MESSAGE_BYTES = 65536
MAX_OBSERVATION_BYTES = 8 * 1024 * 1024
MAX_REQUESTS = 4096
MAX_URL_LENGTH = 8192
MAX_WARNINGS = 16
SESSION_SECONDS = 300
BRIDGE_PREFIX = "__COZONE_MEDIA_V1__"
MSE_PREFIX = "__COZONE_MSE_V1__"
MAX_MSE_MESSAGE_BYTES = 4 * 1024 * 1024      # one whole append payload, base64 (~2MB for 1.5MB raw)
MAX_RECORD_BYTES = 2 * 1024 * 1024 * 1024    # 2GB recording cap
_SEGMENT_EXTENSIONS = (".m4s", ".cmfv", ".cmfa", ".frag", ".ts", ".key")
# v0.52: manifests the page never exposes to JS (consumed fetch bodies, XHR
# arraybuffer, CORS-blocked CDNs) are verified by the owned anonymous transport.
_MANIFEST_SNIFF_SUFFIXES = (".m3u8", ".m3u", ".mpd")
_MANIFEST_SNIFF_MIMES = frozenset({"application/vnd.apple.mpegurl", "application/x-mpegurl",
                                   "audio/mpegurl", "audio/x-mpegurl", "application/dash+xml"})
MAX_MANIFEST_LOOKUPS = 8                     # owned-transport manifest verifications per generation
MAX_PLAIN_MANIFEST_LOOKUPS = 4               # of those, extensionless (API-shaped) URLs; keeps room for real manifests
MAX_MANIFEST_ATTEMPTS = 2                    # one retry for a transient failure (busy request slots, reset connection)
MANIFEST_LOOKUP_SECONDS = 12                 # per-request deadline for one verification batch item
MANIFEST_SLOT_WAIT_SECONDS = 2.0             # bounded wait when a concurrent download holds every physical slot
MAX_MANIFEST_PREFIX_BYTES = 4096             # only the bounded probe prefix is classified
# A DASH root element after an optional XML declaration / comments / whitespace.
# The leading "<" of <MPD> must stay outside the optional prologue groups.
_MPD_ROOT = re.compile(rb"(?:\s|<\?xml[^>]*\?>|<!--.*?-->)*<(?:[A-Za-z_][\w.-]*:)?MPD(?:\s|>|/>)", re.S)


def browser_available() -> bool:
    """A cheap capability hint. Runtime loading can still fail independently."""
    if getattr(sys, "frozen", False):
        try:
            marker = Path(sys._MEIPASS, "cozone_variant.txt").read_text("utf-8").strip().lower()
        except (AttributeError, OSError):
            return False
        if marker != "full":
            return False
    try:
        return all(importlib.util.find_spec(name) is not None for name in (
            "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets"))
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


BROWSER_AVAILABLE = browser_available()


def _navigation_url(value: str, allow_loopback: bool = False) -> str:
    """Validate schemes and literal/local hostnames without DNS or other I/O.

    Chromium remains a browser network stack. This literal check deliberately
    does not claim the pinned-DNS guarantees of media_transport downloads.
    """
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_URL_LENGTH:
        raise ValueError("请输入有效的 HTTP 或 HTTPS 页面地址")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("页面地址含无效控制字符")
    try:
        parsed = urlsplit(value.strip())
        host = (parsed.hostname or "").rstrip(".").lower()
        port = parsed.port
        if (parsed.scheme.lower() not in ("http", "https") or not host
                or parsed.username is not None or parsed.password is not None or "%" in host
                or port is not None and not 1 <= port <= 65535):
            raise ValueError()
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            encoded = host.encode("idna").decode("ascii")
            if ("." not in encoded or encoded.endswith((".localhost", ".local", ".internal"))
                    or encoded == "localhost" or any(not (c.isalnum() or c in ".-") for c in encoded)):
                raise ValueError() from None
        else:
            if not address.is_global and not (allow_loopback and address.is_loopback):
                raise ValueError()
        return urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path or "/", parsed.query, parsed.fragment))
    except (ValueError, UnicodeError):
        raise ValueError("浏览器嗅探仅接受不含凭据的公开 HTTP(S) 页面地址") from None


def _document_key(value: str) -> str:
    parsed = urlsplit(value)
    return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path or "/", parsed.query, ""))


def _alive(value) -> bool:
    if value is None:
        return False
    try:
        from shiboken6 import isValid
        return isValid(value)
    except ImportError:
        return True


def _webengine_classes():
    """Keep optional Qt imports out of module loading and lite application start."""
    from PySide6.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile, QWebEngineScript,
                                       QWebEngineSettings, QWebEngineUrlRequestInterceptor)
    from PySide6.QtWebEngineWidgets import QWebEngineView

    class Interceptor(QWebEngineUrlRequestInterceptor):
        observed = Signal(object)
        notice = Signal(object)

        def __init__(self, parent, allow_loopback):
            super().__init__(parent)
            self._allow_loopback = allow_loopback
            self._lock = threading.Lock()
            self._active = False
            self._generation = self._requests = self._bytes = 0
            self._reported = False

        def activate(self, generation):
            with self._lock:
                self._active = True
                self._generation = generation
                self._requests = self._bytes = 0
                self._reported = False

        def deactivate(self):
            with self._lock:
                self._active = False

        def interceptRequest(self, info):  # noqa: N802
            # No DNS, profile/GUI calls, response-body work or network is allowed
            # here: this callback blocks Chromium's request processing.
            raw = info.requestUrl().toString(QUrl.FullyEncoded)
            if raw == "about:blank":
                return
            resource_type = getattr(info.resourceType(), "name", "unknown")
            first_party = info.firstPartyUrl().toString(QUrl.FullyEncoded)
            record_bytes = sum(len(value.encode("utf-8", errors="replace"))
                               for value in (raw, first_party, resource_type))
            with self._lock:
                if not self._active:
                    info.block(True)
                    return
                self._requests += 1
                self._bytes += record_bytes
                over = self._requests > MAX_REQUESTS or self._bytes > MAX_OBSERVATION_BYTES
                generation = self._generation
                report = over and not self._reported
                if over:
                    self._active = False
                    self._reported = True
            if over:
                info.block(True)
                if report:
                    self.notice.emit((generation, "浏览器观察达到请求或元数据预算，已停止本轮嗅探"))
                return
            try:
                raw = _navigation_url(raw, self._allow_loopback)
            except ValueError:
                info.block(True)
                return
            self.observed.emit((generation, raw, first_party[:MAX_URL_LENGTH], resource_type))

    class Page(QWebEnginePage):
        def __init__(self, profile, parent, owner):
            super().__init__(profile, parent)
            self._owner = weakref.ref(owner)

        def javaScriptConsoleMessage(self, level, message, line, source):  # noqa: N802
            owner = self._owner()
            if _alive(owner) and message.startswith(BRIDGE_PREFIX):
                owner._bridge_message(message)
            elif _alive(owner) and message.startswith(MSE_PREFIX):
                owner._mse_message(message)
            # Do not send third-party page console values or signed URLs to the
            # application's logs. This is a narrow observation bridge only.

        def acceptNavigationRequest(self, url, navigation_type, is_main_frame):  # noqa: N802
            owner = self._owner()
            if not _alive(owner):
                return False
            value = url.toString(QUrl.FullyEncoded)
            if value == "about:blank":
                return True
            if not owner._active:
                return False
            try:
                value = _navigation_url(value, owner._allow_loopback)
            except ValueError:
                owner._warn("已阻止非公开页面或不支持的浏览器跳转")
                return False
            if is_main_frame:
                owner._page_navigation(value)
            return not owner._closed

        def createWindow(self, window_type):  # noqa: N802
            owner = self._owner()
            if _alive(owner) and getattr(owner, "_page", None) is not None:
                return owner._page
            return None

        def chooseFiles(self, mode, old_files, accepted_types):  # noqa: N802
            return []

        def javaScriptAlert(self, origin, message):  # noqa: N802
            pass

        def javaScriptConfirm(self, origin, message):  # noqa: N802
            return False

        def javaScriptPrompt(self, origin, message, default_value):  # noqa: N802
            return False, ""

    return Interceptor, Page, QWebEngineProfile, QWebEngineScript, QWebEngineSettings, QWebEngineView


def _sniff_probe(url, *, referer, cancel, timeout, allow_loopback):
    """One bounded anonymous probe. Loopback is an explicit test-fixture capability only."""
    from ..core import media_transport

    if not allow_loopback:
        return media_transport.probe_media(url, referer=referer, cancel=cancel, timeout=timeout)
    # Test fixtures only: the private per-call loopback capability, never a
    # global transport patch (the GUI may download at the same time).
    request = {"operation": "probe", "url": url, "referer": referer,
               "max_bytes": media_transport.MAX_DOWNLOAD_BYTES, "io_timeout": 3.0,
               "proxy": None, "timeout": timeout}
    result = media_transport._run_owned(request, cancel=cancel, deadline=time.monotonic() + timeout,
                                        allow_loopback=True)
    prefix = base64.b64decode(result["prefix"], validate=True)
    return media_transport.ResponseInfo(result["url"], result["content_type"], result["total_bytes"],
                                        result["status"], result["headers"], prefix)


def _classify_manifest_prefix(prefix, content_type):
    """hls / dash / '' from a bounded response prefix; observation, not a transfer verdict."""
    mime = str(content_type or "").split(";", 1)[0].strip().lower()
    head = bytes(prefix or b"")[:MAX_MANIFEST_PREFIX_BYTES].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith(b"#EXTM3U") or mime in _MANIFEST_SNIFF_MIMES - {"application/dash+xml"}:
        return "hls"
    if mime == "application/dash+xml" or _MPD_ROOT.match(head):
        return "dash"
    return ""


def _verify_manifests(queue, stopped, *, allow_loopback=False, session_seconds=SESSION_SECONDS):
    """Verify queued manifest-shaped URLs off the GUI thread through the owned transport.

    Returns [(url, source, kind)] with kind in ('hls', 'dash'); failures are silent —
    an unverifiable request stays an ordinary observation, never a download claim.
    """
    results = []
    deadline = time.monotonic() + max(1.0, session_seconds)
    for url, source in queue:
        kind, info = "", None
        for attempt in range(MAX_MANIFEST_ATTEMPTS):
            if stopped():
                return results
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return results
            try:
                info = _sniff_probe(url, referer=source, cancel=stopped,
                                    timeout=min(MANIFEST_LOOKUP_SECONDS, remaining),
                                    allow_loopback=allow_loopback)
            except Exception as error:  # noqa: BLE001 - observation only; a failed lookup adds nothing
                # A concurrent GUI download can hold every physical request slot.
                # Wait once, bounded, instead of losing the manifest for the page.
                if attempt + 1 >= MAX_MANIFEST_ATTEMPTS or "请求槽已满" not in str(error):
                    break
                wait = min(MANIFEST_SLOT_WAIT_SECONDS, deadline - time.monotonic())
                if wait <= 0:
                    break
                end = time.monotonic() + wait
                while time.monotonic() < end and not stopped():
                    time.sleep(0.05)
                continue
            if stopped():
                return results
            kind = _classify_manifest_prefix(getattr(info, "prefix", b""), getattr(info, "content_type", ""))
            break
        if kind and info is not None:
            results.append((str(getattr(info, "url", url) or url), source, kind))
    return results


class MediaCaptureBrowser(QWidget):
    """Explicit optional browser with generation-bound immutable observations."""

    candidates_found = Signal(object)
    warning = Signal(str)
    page_changed = Signal(str)
    recording_saved = Signal(object)         # list of playable output paths (P6)
    recording_progress = Signal(object)      # dict(bytes, tracks, capped)
    browser_download_requested = Signal(object)  # dict(url, filename, mime, referer, total_bytes)

    def __init__(self, parent=None, *, allow_test_loopback=False):
        super().__init__(parent)
        self.available = browser_available()
        self._allow_loopback = allow_test_loopback is True
        self._view = self._page = self._profile = self._interceptor = None
        self._script_type = None
        self._closed = self._active = False
        self._generation = 0
        self._token = ""
        self._root_url = self._prepared_url = ""
        self._candidates = ()
        self._warnings = set()
        self._observation_bytes = 0
        self._started = 0.0
        self._script = ""
        self._mse_script = ""
        self._mse_token = ""
        self._mse_recorder = None
        self._mse_session = 0
        self._mse_recording = False
        self._remux_worker = None
        self._remux_loop = None
        self._remux_result = []
        self._sniff_queue = []               # bounded (url, source) manifest verifications this generation
        self._sniff_pending = set()
        self._sniff_done = set()
        self._sniff_worker = None
        self._cookie_jar: dict[tuple[str, str, str], str] = {}
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._placeholder = QLabel("打开公开页面后，在此浏览并播放内容；嗅探结果需要单独确认保存。", self)
        self._placeholder.setWordWrap(True)
        self._placeholder.setAccessibleName("浏览器嗅探说明")
        self._layout.addWidget(self._placeholder)
        if not self.available:
            self._placeholder.setText("此构建没有可用浏览器组件；仍可使用快速页面分析。")
        self._flush = QTimer(self)
        self._flush.setSingleShot(True)
        self._flush.setInterval(80)
        self._flush.timeout.connect(self._publish)
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.timeout.connect(self._expire)

    @property
    def candidates(self):
        return self._candidates

    @property
    def generation(self):
        return self._generation

    def _ensure_view(self):
        if self._closed or not self.available:
            return False
        if self._view is not None:
            return True
        if QApplication.instance() is None:
            self._warn("界面尚未就绪，稍后再打开浏览器嗅探。")
            return False
        profile = view = page = None
        try:
            raw = Path(__file__).resolve().parents[1].joinpath("resources/media_observer.js").read_bytes()
            if not raw or len(raw) > 512 * 1024:
                raise ValueError("observer size")
            self._script = raw.decode("utf-8")
            if "__OG_MEDIA_TOKEN_JSON__" not in self._script:
                raise ValueError("observer token")
            try:
                mse_raw = Path(__file__).resolve().parents[1].joinpath("resources/mse_observer.js").read_bytes()
                mse_text = mse_raw.decode("utf-8")
                self._mse_script = mse_text if "__OG_MSE_TOKEN_JSON__" in mse_text else ""
            except (OSError, ValueError):
                self._mse_script = ""        # MSE recording optional; sniffing still works
            Interceptor, Page, Profile, Script, Settings, View = _webengine_classes()
            profile = Profile()
            profile.setHttpCacheType(Profile.HttpCacheType.MemoryHttpCache)
            profile.setHttpCacheMaximumSize(16 * 1024 * 1024)
            profile.setPersistentCookiesPolicy(Profile.PersistentCookiesPolicy.NoPersistentCookies)
            view = View(self)
            page = Page(profile, view, self)
            # QWebEnginePage's private implementation is destroyed before its
            # QObject children. Keep the profile as a page child so it outlives
            # the complete WebEngine page teardown, including direct parent
            # deletion. Never use an earlier sibling profile under this widget.
            profile.setParent(page)
            interceptor = Interceptor(profile, self._allow_loopback)
            profile.setUrlRequestInterceptor(interceptor)
            interceptor.observed.connect(self._on_request, Qt.QueuedConnection)
            interceptor.notice.connect(self._interceptor_limit, Qt.QueuedConnection)
            profile.downloadRequested.connect(self._download_requested)
            try:
                cstore = profile.cookieStore()
                if cstore is not None:
                    cstore.cookieAdded.connect(self._on_cookie_added)
                    cstore.cookieRemoved.connect(self._on_cookie_removed)
            except Exception:
                pass
            settings = page.settings()
            for name, value in (("LocalStorageEnabled", True), ("LocalContentCanAccessRemoteUrls", False),
                                ("LocalContentCanAccessFileUrls", False), ("HyperlinkAuditingEnabled", False),
                                ("JavascriptCanOpenWindows", True), ("JavascriptCanAccessClipboard", False),
                                ("PlaybackRequiresUserGesture", True), ("WebGLEnabled", False)):
                attribute = getattr(Settings.WebAttribute, name, None)
                if attribute is not None:
                    settings.setAttribute(attribute, value)
            if hasattr(page, "featurePermissionRequested"):
                page.featurePermissionRequested.connect(
                    lambda origin, feature: page.setFeaturePermission(
                        origin, feature, Page.PermissionPolicy.PermissionDeniedByUser))
            view.setPage(page)
            page.urlChanged.connect(self._url_changed)
            page.loadFinished.connect(self._load_finished)
            self._view, self._page, self._profile = view, page, profile
            self._interceptor, self._script_type = interceptor, Script
            self._placeholder.hide()
            self._layout.addWidget(view)
            return True
        except (ImportError, OSError, RuntimeError, ValueError):
            if view is not None and _alive(view):
                view.deleteLater()
            elif profile is not None and _alive(profile):
                profile.deleteLater()
            self.available = False
            self._placeholder.setText("浏览器组件未能启动；仍可使用快速页面分析。")
            self._warn("浏览器组件或观察脚本不可用，请使用快速页面分析或完整版本")
            return False

    def _prepare(self, url):
        self._generation += 1
        self._token = secrets.token_urlsafe(24)
        self._root_url = url
        self._candidates = ()
        self._warnings.clear()
        self._observation_bytes = 0
        self._active = True
        self._started = time.monotonic()
        # Drop the old generation's queue before retiring: retirement pumps the
        # next batch, which must never re-dispatch a previous page's URLs.
        self._sniff_queue = []
        self._sniff_pending = set()
        self._sniff_done = set()
        self._retire_sniff_worker()
        self._flush.stop()
        self._deadline.start(SESSION_SECONDS * 1000)
        script = self._script_type()
        script.setName("Media observer")
        script.setInjectionPoint(self._script_type.InjectionPoint.DocumentCreation)
        script.setWorldId(self._script_type.ScriptWorldId.MainWorld.value)
        script.setRunsOnSubFrames(True)
        script.setSourceCode(self._script.replace("__OG_MEDIA_TOKEN_JSON__", json.dumps(self._token)))
        self._page.scripts().clear()
        self._page.scripts().insert(script)
        self._mse_token = secrets.token_urlsafe(24)
        self._mse_recorder = None
        self._mse_recording = False
        if self._mse_script:
            mse_script = self._script_type()
            mse_script.setName("MSE recorder")
            mse_script.setInjectionPoint(self._script_type.InjectionPoint.DocumentCreation)
            mse_script.setWorldId(self._script_type.ScriptWorldId.MainWorld.value)
            mse_script.setRunsOnSubFrames(True)
            mse_script.setSourceCode(self._mse_script.replace("__OG_MSE_TOKEN_JSON__", json.dumps(self._mse_token)))
            self._page.scripts().insert(mse_script)
        self._interceptor.activate(self._generation)

    def navigate(self, url):
        if self._closed:
            return False
        try:
            url = _navigation_url(url, self._allow_loopback)
        except ValueError as error:
            self._warn(str(error))
            return False
        if not self._ensure_view():
            return False
        self._prepare(url)
        self._prepared_url = _document_key(url)
        self._page.setUrl(QUrl(url))
        return True

    def _page_navigation(self, url):
        if not self._active or self._closed:
            return
        key = _document_key(url)
        if self._active and key == self._prepared_url:
            self._prepared_url = ""
        elif key != _document_key(self._root_url):
            self._prepare(url)

    @Slot(QUrl)
    def _url_changed(self, url):
        if self._closed or not self._active:
            return
        value = url.toString(QUrl.FullyEncoded)
        if value.startswith(("http://", "https://")):
            self._root_url = value
            self.page_changed.emit(value)

    @Slot(bool)
    def _load_finished(self, ok):
        if self._closed or not self._active:
            return
        if ok:
            self.refresh_capture()
        else:
            self._warn("页面未完整加载；已观察到的结果仅代表本轮可见请求和页面内容")

    def refresh_capture(self):
        if self._closed or not self._active or self._page is None:
            return False
        self._page.runJavaScript(
            "if(window.__cozoneMediaObserverRefresh){window.__cozoneMediaObserverRefresh();}",
            self._script_type.ScriptWorldId.MainWorld.value)
        return True

    # ---------------------------------------------------------------- MSE recording (P6)
    @property
    def recording(self):
        return self._mse_recording

    def start_recording(self):
        """Begin capturing MSE append payloads (init segments re-sent so mid-stream is playable)."""
        if self._closed or not self._active or self._page is None or not self._mse_script:
            return False
        from ..core.mse_recorder import MSERecorder
        self._mse_recorder = MSERecorder(max_bytes=MAX_RECORD_BYTES)
        self._mse_session += 1
        self._mse_recording = True
        self._page.runJavaScript(
            f"if(window.__cozoneMSESetRecord){{window.__cozoneMSESetRecord({self._mse_session});}}",
            self._script_type.ScriptWorldId.MainWorld.value)
        return True

    def stop_recording(self, *, wait: bool = True):
        """Stop capture, remux recorded runs off the GUI thread, emit recording_saved."""
        if not self._mse_recording:
            return []
        self._mse_recording = False
        if self._page is not None and not self._closed:
            self._page.runJavaScript(
                "if(window.__cozoneMSESetRecord){window.__cozoneMSESetRecord(0);}",
                self._script_type.ScriptWorldId.MainWorld.value)
        recorder, self._mse_recorder = self._mse_recorder, None
        if recorder is None:
            return []
        results = recorder.finish()
        if not results:
            self._warn("未录到可播放的媒体段；请从头播放并等待初始化段后再录制")
            return []
        self._retire_remux_worker()
        from ..core.mse_remux import remux_recordings
        from .qthreads import FnWorker

        out_dir = Path(tempfile.mkdtemp(prefix="og-mse-recording-"))
        self._remux_result = []

        def work(stopped):
            return remux_recordings(results, out_dir, cancel=stopped)

        worker = FnWorker(work, abandon=False)
        self._remux_worker = worker
        worker.done.connect(self._on_remux_done, Qt.QueuedConnection)
        worker.finished.connect(self._retire_remux_worker, Qt.QueuedConnection)
        worker.start()
        if wait and not self._closed:
            loop = QEventLoop(self)
            self._remux_loop = loop
            try:
                if self._remux_worker is worker:
                    loop.exec()
            finally:
                if self._remux_loop is loop:
                    self._remux_loop = None
            return list(self._remux_result)
        return []

    @Slot(object, object)
    def _on_remux_done(self, paths, error):
        worker = self.sender()
        if self._closed or worker is not self._remux_worker:
            return
        if error is not None:
            self._remux_result = []
            self._warn(f"录制合成失败：{error}")
        else:
            self._remux_result = list(paths or [])
            self.recording_saved.emit(self._remux_result)
        if self._remux_loop is not None and self._remux_loop.isRunning():
            self._remux_loop.quit()

    @Slot()
    def _retire_remux_worker(self):
        from .qthreads import disconnect_all, release
        worker, self._remux_worker = self._remux_worker, None
        if self._remux_loop is not None and self._remux_loop.isRunning():
            self._remux_loop.quit()
        if worker is None:
            return
        worker.cancel()
        disconnect_all(worker.done, worker.finished)
        release(worker)

    def _mse_message(self, message):
        if self._closed or not self._mse_recording or self._mse_recorder is None:
            return
        if not isinstance(message, str) or len(message) > MAX_MSE_MESSAGE_BYTES:
            return
        try:
            payload = json.loads(message[len(MSE_PREFIX):])
        except (ValueError, TypeError, RecursionError):
            return
        if not isinstance(payload, dict) or payload.get("v") != 1 or payload.get("token") != self._mse_token:
            return
        if payload.get("type") != "data":
            return
        data = payload.get("data")
        sb = str(payload.get("sb") or "")
        if not isinstance(data, str) or not sb:
            return
        try:
            raw = base64.b64decode(data, validate=True)
        except (ValueError, TypeError):
            return
        mime = str(payload.get("mime") or "")
        existing = self._mse_recorder.tracks.get(sb)
        if existing is not None and mime and existing.mime != mime:
            self._mse_recorder.change_type(sb, mime)
        self._mse_recorder.append(sb, mime, raw)
        self.recording_progress.emit({"bytes": self._mse_recorder.total,
                                      "tracks": len(self._mse_recorder.tracks),
                                      "capped": self._mse_recorder.capped})
        if self._mse_recorder.capped:
            self._warn("录制达到 2GB 上限，已自动停止")
            self.stop_recording(wait=False)

    @Slot(object)
    def _on_request(self, record):
        if self._closed or not self._active or not isinstance(record, tuple) or len(record) != 4:
            return
        generation, url, first_party, resource_type = record
        if generation != self._generation:
            return
        self._observation_bytes += sum(len(value.encode("utf-8", errors="replace"))
                                       for value in (url, first_party, resource_type))
        if self._observation_bytes > MAX_OBSERVATION_BYTES:
            self._limit("请求与页面观察达到元数据总预算，已停止本轮嗅探")
            return
        if urlsplit(url).path.lower().endswith(_SEGMENT_EXTENSIONS):
            return
        same_document = bool(first_party) and _document_key(first_party) == _document_key(self._root_url)
        if first_party and not same_document:
            # v0.52: a manifest owned by another document (iframe player, CDN
            # worker) never reaches this page's JS observers. Verify it with the
            # owned transport instead of dropping it. HTML/asset sub-requests are
            # not manifests and stay out of the bounded verification budget.
            if self._manifest_shaped(url) or resource_type in ("ResourceTypeMedia", "ResourceTypeXhr",
                                                               "ResourceTypeOther"):
                self._queue_manifest_sniff(url, first_party)
            return
        if not first_party and resource_type != "ResourceTypeMainFrame":
            return
        self._accept_events((dict(url=url, kind="", mime="", source_url=first_party or self._root_url,
                                  evidence="browser-request:" + resource_type),))
        # v0.52: extensionless manifests (/play?id=…) are invisible to every
        # URL-shape heuristic. Media/XHR/fetch requests from this document get a
        # bounded prefix probe so an octet-stream #EXTM3U body is still found.
        if resource_type in ("ResourceTypeMedia", "ResourceTypeXhr", "ResourceTypeOther"):
            self._queue_manifest_sniff(url, first_party or self._root_url)

    # ------------------------------------------------- owned manifest verification (v0.52)
    @staticmethod
    def _manifest_shaped(url):
        path = urlsplit(url).path.lower()
        return path.endswith(_MANIFEST_SNIFF_SUFFIXES)

    def _queue_manifest_sniff(self, url, source):
        """Queue one bounded owned-transport verification; never blocks the GUI thread."""
        if self._closed or not self._active or url in self._sniff_pending or url in self._sniff_done:
            return
        # _sniff_pending holds every queued URL (the queue itself is drained into
        # the worker), so it is the one budget ledger; _sniff_done adds the
        # verified ones after a batch. Counting the queue too would double-count.
        attempted = self._sniff_pending | self._sniff_done
        if len(attempted) >= MAX_MANIFEST_LOOKUPS:
            return
        if not self._manifest_shaped(url):
            # Extensionless requests are mostly page APIs. Cap them separately so
            # a noisy page cannot spend the whole budget before its real manifest.
            if sum(1 for item in attempted if not self._manifest_shaped(item)) >= MAX_PLAIN_MANIFEST_LOOKUPS:
                return
        if any(candidate.url == url and candidate.kind in ("hls", "dash") for candidate in self._candidates):
            return
        self._sniff_pending.add(url)
        self._sniff_queue.append((url, source))
        self._pump_manifest_sniff()

    def _pump_manifest_sniff(self):
        if self._closed or not self._active or self._sniff_worker is not None or not self._sniff_queue:
            return
        from .qthreads import FnWorker
        queue, self._sniff_queue = self._sniff_queue, []
        generation = self._generation
        allow_loopback = self._allow_loopback
        remaining = max(1.0, SESSION_SECONDS - (time.monotonic() - self._started))

        def work(stopped):
            # Only plain values enter the thread; the widget may be deleted while it runs.
            return _verify_manifests(queue, stopped, allow_loopback=allow_loopback,
                                     session_seconds=remaining)

        worker = FnWorker(work, abandon=False)
        worker.generation = generation
        self._sniff_worker = worker
        worker.done.connect(self._on_manifest_sniff, Qt.QueuedConnection)
        worker.finished.connect(self._retire_sniff_worker, Qt.QueuedConnection)
        worker.start()

    @Slot(object, object)
    def _on_manifest_sniff(self, results, error):
        worker = self.sender()
        if self._closed or worker is not self._sniff_worker or worker.generation != self._generation:
            return
        self._sniff_done.update(url for url, _source, _kind in (results or ()))
        if error or not isinstance(results, list):
            return
        events = []
        for url, source, kind in results:
            if kind in ("hls", "dash") and isinstance(url, str) and isinstance(source, str):
                events.append(dict(url=url, kind=kind, mime="", source_url=source,
                                   evidence="browser-request-manifest"))
        if events:
            self._accept_events(events)

    @Slot()
    def _retire_sniff_worker(self):
        from .qthreads import disconnect_all, release
        worker, self._sniff_worker = self._sniff_worker, None
        if worker is None:
            return
        worker.cancel()
        disconnect_all(worker.done, worker.finished)
        release(worker)
        if not self._closed and self._active:
            self._pump_manifest_sniff()

    def _bridge_message(self, message):
        if self._closed or not self._active:
            return
        if not isinstance(message, str) or len(message) > MAX_MESSAGE_BYTES:
            return
        length = len(message.encode("utf-8", errors="replace"))
        if length > MAX_MESSAGE_BYTES:
            return
        try:
            payload = json.loads(message[len(BRIDGE_PREFIX):])
        except (ValueError, TypeError, RecursionError):
            return
        if (not isinstance(payload, dict) or payload.get("v") != 1 or payload.get("token") != self._token
                or not isinstance(payload.get("events", []), list) or len(payload.get("events", [])) > 64):
            return
        # An old document's console messages must not consume the new session's
        # budget. Token validation precedes accounting and any stopping action.
        self._observation_bytes += length
        if self._observation_bytes > MAX_OBSERVATION_BYTES:
            self._limit("请求与页面观察达到元数据总预算，已停止本轮嗅探")
            return
        source = payload.get("source_url", "")
        if not isinstance(source, str) or len(source) > MAX_URL_LENGTH:
            return
        source = source if source.startswith(("https://", "http://")) else self._root_url
        events = []
        for event in payload.get("events", []):
            if not isinstance(event, dict):
                continue
            item = dict(event)
            item["source_url"] = source
            events.append(item)
        self._accept_events(events)
        notices = payload.get("warnings", [])
        if isinstance(notices, list):
            for notice in notices[:MAX_WARNINGS]:
                if notice in ("blob", "mse", "protected", "body_limit", "candidate_limit", "metadata_limit"):
                    self._warn({"blob": "发现 blob 媒体；请等待原始媒体地址或清单，blob 地址不能直接保存",
                                "mse": "发现分段媒体播放；请优先选择实际媒体清单",
                                "protected": "页面出现受保护媒体，观察结果不代表可以解密或保存",
                                "body_limit": "部分响应超过观察文本预算，未读取完整内容",
                                "candidate_limit": "页面候选数量达到上限，结果为有界快照",
                                "metadata_limit": "页面观察达到元数据预算，结果可能不完整"}[notice])

    def _accept_events(self, events):
        from ..core.media_discovery import make_candidate, merge_candidates

        found = []
        for event in events:
            if not isinstance(event, dict):
                continue
            url, kind = event.get("url", ""), event.get("kind", "")
            mime, title = event.get("mime", ""), event.get("title", "")
            source, evidence = event.get("source_url", self._root_url), event.get("evidence", "browser-observed")
            if (not all(isinstance(value, str) for value in (url, kind, mime, title, source, evidence))
                    or len(url) > MAX_URL_LENGTH or len(source) > MAX_URL_LENGTH or len(mime) > 128
                    or len(title) > 256 or len(evidence) > 96
                    or kind not in ("", "image", "video", "audio", "subtitle", "document", "hls", "dash", "unknown")):
                continue
            try:
                url = _navigation_url(url, self._allow_loopback)
            except ValueError:
                continue
            if urlsplit(url).path.lower().endswith(_SEGMENT_EXTENSIONS):
                continue
            candidate = make_candidate(url, kind=kind, mime=mime, title=title, source_url=source,
                                       evidence=(evidence,))
            if candidate is not None and candidate.kind != "unknown":
                found.append(candidate)
        if not found:
            return
        merged = merge_candidates((*self._candidates, *found), limit=MAX_CANDIDATES)
        if len(merged) >= MAX_CANDIDATES:
            self._warn("候选数量达到上限；保留已观察结果，不继续扩充")
        if merged != self._candidates:
            self._candidates = merged
            if not self._flush.isActive():
                self._flush.start()

    @Slot()
    def _publish(self):
        if not self._closed and self._active:
            self.candidates_found.emit(self._candidates)

    @Slot(object)
    def _on_cookie_added(self, cookie):
        try:
            name = bytes(cookie.name()).decode("utf-8", errors="ignore").strip()
            val = bytes(cookie.value()).decode("utf-8", errors="ignore").strip()
            dom = str(cookie.domain() or "").strip().lower()
            path = str(cookie.path() or "/").strip() or "/"
            if name and dom and len(self._cookie_jar) < 512:
                self._cookie_jar[(dom, path, name)] = val
        except Exception:
            pass

    @Slot(object)
    def _on_cookie_removed(self, cookie):
        try:
            name = bytes(cookie.name()).decode("utf-8", errors="ignore").strip()
            dom = str(cookie.domain() or "").strip().lower()
            path = str(cookie.path() or "/").strip() or "/"
            self._cookie_jar.pop((dom, path, name), None)
        except Exception:
            pass

    def cookies_header_for_url(self, url: str) -> str:
        """Build a domain-matched Cookie header string from the active disposable browser session."""
        host = (urlsplit(url).hostname or "").lower()
        req_path = urlsplit(url).path or "/"
        if not host or not self._cookie_jar:
            return ""
        pairs: dict[str, str] = {}
        for (dom, path, name), val in list(self._cookie_jar.items()):
            clean_dom = dom.lstrip(".")
            if not clean_dom:
                continue
            if host == clean_dom or host.endswith("." + clean_dom):
                if req_path.startswith(path) or path == "/":
                    pairs[name] = val
        return "; ".join(f"{k}={v}" for k, v in pairs.items())

    @Slot(object)
    def _download_requested(self, download):
        # Record MIME evidence AND emit takeover payload (including matching session cookies + UA)
        # so Studio can hand off the real download URL straight to the multi-chunk transfer queue.
        try:
            if self._active and not self._closed:
                url_str = download.url().toString(QUrl.FullyEncoded)
                mime_str = download.mimeType()[:128]
                fname = download.suggestedFileName()[:256]
                self._accept_events((dict(url=url_str, kind="",
                    mime=mime_str, title=fname,
                    source_url=self._root_url, evidence="browser-download-mime"),))
                if url_str.startswith(("http://", "https://")):
                    total_b = 0
                    try:
                        total_b = max(0, int(download.totalBytes() or 0))
                    except Exception:
                        total_b = 0
                    cookie_hdr = self.cookies_header_for_url(url_str)
                    if not cookie_hdr and self._root_url:
                        cookie_hdr = self.cookies_header_for_url(self._root_url)
                    ua = ""
                    try:
                        if self._profile is not None:
                            ua = str(self._profile.httpUserAgent() or "")[:256]
                    except Exception:
                        ua = ""
                    self.browser_download_requested.emit({
                        "url": url_str,
                        "filename": fname,
                        "mime": mime_str,
                        "referer": self._root_url,
                        "total_bytes": total_b,
                        "cookie": cookie_hdr,
                        "user_agent": ua,
                    })
        finally:
            download.cancel()

    def _warn(self, message):
        if self._closed or message in self._warnings or len(self._warnings) >= MAX_WARNINGS:
            return
        self._warnings.add(message)
        self.warning.emit(message)

    @Slot(str)
    def _limit(self, message):
        if self._closed or not self._active:
            return
        self._warn(message)
        self.stop()

    @Slot(object)
    def _interceptor_limit(self, notice):
        if (isinstance(notice, tuple) and len(notice) == 2 and notice[0] == self._generation
                and isinstance(notice[1], str)):
            self._limit(notice[1])

    @Slot()
    def _expire(self):
        self._limit("本轮浏览器观察已达到五分钟时限；可重新打开页面开始新一轮")

    def stop(self):
        self._active = False
        self._generation += 1
        self._token = ""
        self._sniff_queue = []
        self._cookie_jar.clear()
        self._retire_sniff_worker()
        self._deadline.stop()
        self._flush.stop()
        if self._interceptor is not None:
            self._interceptor.deactivate()
        if self._page is not None and _alive(self._page):
            self._page.triggerAction(self._page.WebAction.Stop)
            self._page.runJavaScript(
                "if(window.__cozoneMediaObserverStop){window.__cozoneMediaObserverStop();}",
                self._script_type.ScriptWorldId.MainWorld.value)
            # Unload all frames and observers rather than leaving old page JS
            # running after Stop. No default-profile page is ever constructed.
            self._page.setUrl(QUrl("about:blank"))

    def close_capture(self):
        if self._closed:
            return
        self.stop()
        self._retire_remux_worker()
        self._closed = True
        view = self._view
        self._view = self._page = self._profile = self._interceptor = None
        if view is not None and _alive(view):
            self._layout.removeWidget(view)
            view.hide()
            # Page is a child of view and profile is a child of page. Their
            # native destruction order is page before profile, even if the
            # enclosing widget is deleted immediately after this call.
            view.deleteLater()

    def closeEvent(self, event):  # noqa: N802
        self.close_capture()
        super().closeEvent(event)
