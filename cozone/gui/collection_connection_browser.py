"""Disposable, origin-bound account browsing and explicitly armed downloads.

Cookies and local storage remain inside one unnamed WebEngine profile.  Nothing
in this module reads a cookie, attaches to another profile, publishes a file, or
claims that opening a login page proves authorization.  The queue owner grants
one transfer and owns its nonce staging directory and subsequent validation.
"""
from __future__ import annotations

import ipaddress
import json
from collections import OrderedDict
from pathlib import Path
import re
import stat
import threading
import time
from urllib.parse import urlsplit, urlunsplit
import weakref

from PySide6.QtCore import QThread, Qt, QTimer, QUrl, Signal
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from .media_capture_browser import browser_available

MAX_LINKS = 128
MAX_SNAPSHOT_BYTES = 65536
MAX_URL_BYTES = 16384
MAX_TRANSFER_BYTES = 1024 * 1024 * 1024
_BASENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_FILE = re.compile(r"\.(epub|pdf|flac|wav|mp3|m4a|ogg|oga|opus|aac)(?:$|[?#])", re.I)
_SNAPSHOT = r"""(() => {
 const links=[],encoder=new TextEncoder(),anchors=document.querySelectorAll('a[href]');
 const page_url=String(location.href),title=String(document.title||'').slice(0,512);
 let bytes=encoder.encode(JSON.stringify({page_url,title,links:[],truncated:false})).length,truncated=false;
 for (let index=0;index<Math.min(anchors.length,4096);index++) {
  const a=anchors[index];
  if (links.length>=128) break;
  const r=a.getBoundingClientRect(),s=getComputedStyle(a);
  if (!r.width || !r.height || s.display==='none' || s.visibility==='hidden') continue;
  const href=String(a.href||'');
  if (!a.hasAttribute('download') && !/\.(epub|pdf|flac|wav|mp3|m4a|ogg|oga|opus|aac)(?:$|[?#])/i.test(href)
      && !a.matches('.dlButton,[data-download-url],.item-download-options a')) continue;
  const candidate={url:href.slice(0,16384),text:String(a.textContent||'').trim().slice(0,512),
   mime:String(a.getAttribute('type')||'').slice(0,128),
   suggestedname:String(a.getAttribute('download')||'').slice(0,256)};
  const size=encoder.encode(JSON.stringify(candidate)).length+1;
  if (bytes+size>64000) {truncated=true;break;}
  links.push(candidate);bytes+=size;
 }
 if (links.length>=128 || anchors.length>4096) truncated=true;
 return JSON.stringify({page_url,title,links,truncated});
})()"""


def _url(value, test_origin=""):
    if (not isinstance(value, str) or not value or len(value.encode("utf-8")) > MAX_URL_BYTES
            or value != value.strip() or "\\" in value or any(ord(c) < 33 or ord(c) == 127 for c in value)):
        raise ValueError("来源地址无效")
    try:
        p = urlsplit(value)
        host = (p.hostname or "").rstrip(".").lower()
        port = p.port
        if not host or p.username is not None or p.password is not None or "%" in host or port == 0:
            raise ValueError
        ascii_host = host.encode("idna").decode("ascii")
        origin = p.scheme.lower() + "://" + ("[" + ascii_host + "]" if ":" in ascii_host else ascii_host)
        if port is not None and port != (443 if p.scheme.lower() == "https" else 80):
            origin += ":" + str(port)
        fixture = bool(test_origin and origin == test_origin)
        if p.scheme.lower() != "https" and not fixture:
            raise ValueError
        try:
            address = ipaddress.ip_address(ascii_host)
        except ValueError:
            if ("." not in ascii_host or ascii_host.endswith((".local", ".localhost", ".internal"))
                    or all(re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)", x) for x in ascii_host.split("."))
                    or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", x)
                               for x in ascii_host.split("."))):
                raise ValueError
        else:
            if not address.is_global and not (fixture and address.is_loopback):
                raise ValueError
        return urlunsplit((p.scheme.lower(), p.netloc, p.path or "/", p.query, p.fragment)), origin
    except (ValueError, UnicodeError):
        raise ValueError("来源仅接受不含凭据的公开 HTTPS 地址") from None


def _fixture_origin(value):
    """Internal test-only constructor input, never a source configuration field."""
    if not value:
        return ""
    p = urlsplit(value)
    try:
        address = ipaddress.ip_address(p.hostname or "")
        if (p.scheme != "http" or not address.is_loopback or p.username or p.password
                or p.path not in ("", "/") or p.query or p.fragment or not p.port):
            raise ValueError
    except (ValueError, UnicodeError):
        raise ValueError("测试来源必须是明确的 HTTP 回环 origin") from None
    normalized = f"http://[{address}]:{p.port}" if address.version == 6 else f"http://{address}:{p.port}"
    return normalized


def _alive(value):
    if value is None:
        return False
    try:
        from shiboken6 import isValid
        return isValid(value)
    except ImportError:
        return True


def _plain(value, maximum):
    value = str(value)[:maximum].encode("utf-8", errors="replace").decode("utf-8")
    return "".join(c for c in value if ord(c) >= 32 and ord(c) != 127)


def _directory(value):
    path = Path(value)
    if (not path.is_absolute() or str(path).startswith(("\\\\", "//"))
            or ".." in path.parts):
        raise ValueError("下载暂存目录必须是绝对路径")
    for parent in (path, *path.parents):
        s = parent.lstat()
        if stat.S_ISLNK(s.st_mode) or getattr(s, "st_file_attributes", 0) & 0x400:
            raise ValueError("下载暂存目录不能经过链接或重解析点")
    path = path.resolve(strict=True)
    if not path.is_dir() or any(path.iterdir()):
        raise ValueError("下载暂存目录必须是本次任务的新空目录")
    s = path.stat()
    return path, (s.st_dev, s.st_ino)


def _stage_name(value):
    if (not isinstance(value, str) or not _BASENAME.fullmatch(value) or value.endswith(".")
            or value.partition(".")[0].upper() in {"CON", "PRN", "AUX", "NUL"}
            or re.fullmatch(r"(?:COM|LPT)[1-9]", value.partition(".")[0], re.I)):
        raise ValueError("下载暂存文件名无效")
    return value


class BrowserConnectionWidget(QWidget):
    """One disposable source session, with at most four queue-owned transfers."""

    links_ready = Signal(object)
    download_offered = Signal(object)
    transfer_progress = Signal(str, int, int)
    transfer_finished = Signal(str, object)
    notice = Signal(str)
    closed = Signal()

    def __init__(self, preset, parent=None, *, test_origin=""):
        super().__init__(parent)
        self.preset = preset
        self._test_origin = _fixture_origin(test_origin)
        start = getattr(preset, "login_url", "") or getattr(preset, "homepage", "")
        _, self._origin = _url(start, self._test_origin)
        if self._test_origin and self._origin != self._test_origin:
            raise ValueError("测试来源和预置来源不一致")
        self.available = browser_available()
        self._view = self._page = self._download_page = self._profile = self._interceptor = None
        self._generation = 0
        self._jobs = {}
        self._closing = self._closed = self._closed_emitted = False
        self._last_notice = ""
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._label = QLabel("在独立会话中登录来源，选择文件后加入下载。", self)
        self._label.setTextFormat(Qt.TextFormat.PlainText)
        self._label.setWordWrap(True)
        self._layout.addWidget(self._label)
        self._watch = QTimer(self)
        self._watch.setInterval(100)
        self._watch.timeout.connect(self._watch_transfer)

    @property
    def generation(self):
        return self._generation

    @property
    def active_job_id(self):
        return next(iter(self._jobs), "")

    @property
    def active_job_ids(self):
        return tuple(self._jobs)

    def _thread(self):
        if QThread.currentThread() is not self.thread():
            raise RuntimeError("来源浏览器操作必须在界面线程执行")

    def _notify(self, text):
        if not self._closed and text != self._last_notice:
            self._last_notice = text
            self.notice.emit(text)

    def _same_origin(self, value):
        normalized, origin = _url(value, self._test_origin)
        if origin != self._origin:
            raise ValueError("已阻止跨来源跳转；请明确连接目标来源")
        return normalized

    def _file_url(self, value):
        normalized, origin = _url(value, self._test_origin)
        if origin == self._origin:
            return normalized
        # Cross-host files are a capability of immutable built-in presets,
        # never a wildcard supplied by source JSON or page content. Cookies
        # stay in Chromium's native domain-scoped store.
        from ..core.collection_connection import connection_file_allowed

        if not connection_file_allowed(self.preset, normalized):
            raise ValueError("文件地址不在该来源预置的官方下载主机范围内")
        return normalized

    def _ensure(self):
        self._thread()
        if self._closed or self._closing:
            raise RuntimeError("来源会话已经关闭")
        if self._page is not None:
            return
        if not self.available:
            raise RuntimeError("此构建不含授权浏览器，请使用完整版")
        from PySide6.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile, QWebEngineScript,
                                           QWebEngineSettings, QWebEngineUrlRequestInterceptor)
        from PySide6.QtWebEngineWidgets import QWebEngineView
        owner_ref = weakref.ref(self)

        class Page(QWebEnginePage):
            def acceptNavigationRequest(page, url, navigation_type, main_frame):
                owner = owner_ref()
                if not _alive(owner) or owner._closed or owner._closing:
                    return False
                value = url.toString(QUrl.ComponentFormattingOption.FullyEncoded)
                if value == "about:blank":
                    return True
                try:
                    if page is owner._page:
                        owner._same_origin(value)
                    else:
                        job = next((j for j in owner._jobs.values() if j["page"] is page), None)
                        if job is None or job.get("retiring"):
                            return False
                        owner._file_url(value)
                except ValueError as error:
                    owner._notify(str(error))
                    return False
                if main_frame and page is owner._page:
                    if owner._jobs:
                        owner._notify("请先等待或取消当前文件下载，再切换页面")
                        return False
                    owner._generation += 1
                return True

            def createWindow(page, window_type):
                owner = owner_ref()
                if _alive(owner):
                    owner._notify("来源弹窗未打开；请在当前来源会话内操作")
                return None

            def chooseFiles(page, *args):
                return []

            def javaScriptConsoleMessage(page, *args):
                pass

        class Interceptor(QWebEngineUrlRequestInterceptor):
            def __init__(interceptor, parent):
                super().__init__(parent)
                interceptor._methods = OrderedDict()
                interceptor._unsafe_offer_urls = set()
                interceptor._offers_disabled = False
                interceptor._lock = threading.Lock()

            def method_for(interceptor, value):
                with interceptor._lock:
                    return interceptor._methods.get(value, b"")

            def can_offer(interceptor, value):
                with interceptor._lock:
                    return (not interceptor._offers_disabled and value not in interceptor._unsafe_offer_urls
                            and interceptor._methods.get(value) == b"GET")

            def interceptRequest(interceptor, info):
                owner = owner_ref()
                if not _alive(owner) or owner._closed or owner._closing:
                    info.block(True)
                    return
                raw = info.requestUrl().toString(QUrl.ComponentFormattingOption.FullyEncoded)
                if raw == "about:blank":
                    return
                try:
                    # Public HTTPS subresources may be needed by the source's
                    # login form. Chromium applies native cookie origin rules;
                    # no credential headers are copied or inspected here.
                    _url(raw, owner._test_origin)
                except ValueError:
                    info.block(True)
                    return
                with interceptor._lock:
                    method = bytes(info.requestMethod())
                    interceptor._methods.pop(raw, None)
                    interceptor._methods[raw] = method
                    # A late POST response must not be called replayable just
                    # because a newer GET to the same URL finished first.
                    if method != b"GET":
                        if len(interceptor._unsafe_offer_urls) < 256:
                            interceptor._unsafe_offer_urls.add(raw)
                        else:
                            interceptor._offers_disabled = True
                    while len(interceptor._methods) > 256:
                        interceptor._methods.popitem(last=False)

        profile = QWebEngineProfile()  # unnamed: never the user's default profile
        profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.MemoryHttpCache)
        profile.setHttpCacheMaximumSize(8 * 1024 * 1024)
        profile.setPersistentCookiesPolicy(QWebEngineProfile.PersistentCookiesPolicy.NoPersistentCookies)
        if hasattr(profile, "setPersistentPermissionsPolicy"):
            profile.setPersistentPermissionsPolicy(QWebEngineProfile.PersistentPermissionsPolicy.StoreInMemory)
        view = QWebEngineView(self)
        page = Page(profile, view)
        view.setPage(page)
        # Both pages are under view. Parent profile last so forced widget
        # destruction also destroys the complete pages before their profile.
        profile.setParent(self)
        interceptor = Interceptor(profile)
        profile.setUrlRequestInterceptor(interceptor)
        profile.downloadRequested.connect(self._download_requested, Qt.ConnectionType.DirectConnection)
        for p in (page,):
            settings = p.settings()
            for name, enabled in (("LocalStorageEnabled", True), ("LocalContentCanAccessRemoteUrls", False),
                                  ("LocalContentCanAccessFileUrls", False), ("JavascriptCanOpenWindows", False),
                                  ("JavascriptCanAccessClipboard", False), ("HyperlinkAuditingEnabled", False)):
                attribute = getattr(QWebEngineSettings.WebAttribute, name, None)
                if attribute is not None:
                    settings.setAttribute(attribute, enabled)
            if hasattr(p, "featurePermissionRequested"):
                p.featurePermissionRequested.connect(
                    lambda origin, feature, bound=p: bound.setFeaturePermission(
                        origin, feature, QWebEnginePage.PermissionPolicy.PermissionDeniedByUser))
        profile.destroyed.connect(lambda: BrowserConnectionWidget._profile_gone(owner_ref))
        self._view, self._page, self._download_page, self._profile = view, page, None, profile
        self._page_class, self._settings_type = Page, QWebEngineSettings
        self._interceptor = interceptor
        self._script_world = QWebEngineScript.ScriptWorldId.ApplicationWorld.value
        self._layout.addWidget(view)
        self._label.hide()

    def navigate(self, url):
        self._thread()
        value = self._same_origin(url)
        if self._jobs:
            raise RuntimeError("请先取消当前文件下载")
        self._ensure()
        self._page.setUrl(QUrl(value))

    def collect_links(self):
        self._thread()
        self._ensure()
        generation = self._generation
        owner_ref = weakref.ref(self)

        def ready(raw):
            owner = owner_ref()
            if not _alive(owner) or owner._closed or owner._closing or owner._generation != generation:
                return
            try:
                if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_SNAPSHOT_BYTES:
                    raise ValueError("页面文件列表超过读取预算")
                data = json.loads(raw)
                page_url = owner._same_origin(data["page_url"])
                if not isinstance(data["links"], list) or len(data["links"]) > MAX_LINKS:
                    raise ValueError("页面文件列表无效")
                links = []
                seen = set()
                for row in data["links"]:
                    if not isinstance(row, dict):
                        continue
                    try:
                        url = owner._file_url(row.get("url", ""))
                    except ValueError:
                        continue
                    if url in seen:
                        continue
                    seen.add(url)
                    match = _FILE.search(url)
                    links.append(dict(url=url, text=_plain(row.get("text", ""), 512),
                        mime=_plain(row.get("mime", ""), 128), format=match.group(1).lower() if match else "",
                        suggestedname=_plain(row.get("suggestedname", ""), 256)))
                owner.links_ready.emit(dict(generation=generation, page_url=page_url,
                    title=_plain(data.get("title", ""), 512), links=tuple(links),
                    truncated=data.get("truncated") is True))
            except (ValueError, TypeError, KeyError):
                owner._notify("当前来源页面尚未提供可读取的文件列表；请在来源内完成登录或打开作品详情")

        self._page.runJavaScript(_SNAPSHOT, self._script_world, ready)

    def start_transfer(self, job_id, url, stage_directory, stage_name, max_bytes):
        self._thread()
        if not isinstance(job_id, str) or not _ID.fullmatch(job_id):
            raise ValueError("下载任务标识无效")
        value = self._file_url(url)
        stage_name = _stage_name(stage_name)
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_TRANSFER_BYTES:
            raise ValueError("下载大小预算无效")
        if job_id in self._jobs or len(self._jobs) >= 4:
            raise RuntimeError("此来源的下载槽位已满或任务标识重复")
        directory, identity = _directory(stage_directory)
        if any(job["directory"] == directory for job in self._jobs.values()):
            raise ValueError("每个下载任务必须使用独立暂存目录")
        self._ensure()
        # One page per attempt is the request-lineage token. A cancelled
        # request's late headers must never become the next job's download.
        download_page = self._page_class(self._profile, self._view)
        for name, enabled in (("LocalStorageEnabled", True), ("LocalContentCanAccessRemoteUrls", False),
                              ("LocalContentCanAccessFileUrls", False), ("JavascriptCanOpenWindows", False),
                              ("JavascriptCanAccessClipboard", False), ("HyperlinkAuditingEnabled", False)):
            attribute = getattr(self._settings_type.WebAttribute, name, None)
            if attribute is not None:
                download_page.settings().setAttribute(attribute, enabled)
        self._download_page = download_page
        job = dict(id=job_id, url=value, generation=self._generation, directory=directory,
            directory_identity=identity, name=stage_name, path=directory / stage_name, maximum=max_bytes,
            request=None, page=download_page, cancelled=False, error="", started=time.monotonic())
        self._jobs[job_id] = job
        self._watch.start()
        try:
            download_page.download(QUrl(value), stage_name)
        except RuntimeError:
            job["error"] = "浏览器未能开始文件传输"
            self._finish_without_request(job)

    def _download_requested(self, request):
        job = next((value for value in self._jobs.values() if request.page() is value["page"]), None)
        try:
            value = self._file_url(request.url().toString(QUrl.ComponentFormattingOption.FullyEncoded))
            if (not job or self._closed or self._closing or job.get("retiring") or job["request"] is not None
                    or request.page() is not job["page"] or request.isSavePageDownload()):
                if not job and not self._closed and not self._closing and not request.isSavePageDownload():
                    self._offer_download(request, value)
                raise ValueError("请先选择文件加入下载队列")
            # The only initiator on this unique blank page is our own fixed
            # QWebEnginePage.download(url) call. A profile-wide request cache
            # cannot prove lineage and must not reject a slow known GET when
            # unrelated resource requests evict its URL. Unarmed offers below
            # still require the conservative observed-method policy.
            if request.mimeType().partition(";")[0].lower() in ("text/html", "application/xhtml+xml"):
                raise ValueError("来源返回了登录或网页内容，请在来源中完成授权后重试")
            if request.totalBytes() > job["maximum"]:
                raise ValueError("来源文件超过本次下载大小上限")
            current = job["directory"].lstat()
            if ((current.st_dev, current.st_ino) != job["directory_identity"]
                    or stat.S_ISLNK(current.st_mode) or getattr(current, "st_file_attributes", 0) & 0x400
                    or any(job["directory"].iterdir())):
                raise ValueError("下载暂存目录已改变")
            request.setDownloadDirectory(str(job["directory"]))
            request.setDownloadFileName(job["name"])
            if (Path(request.downloadDirectory()).resolve() != job["directory"]
                    or request.downloadFileName() != job["name"]):
                raise ValueError("浏览器未接受指定的下载暂存路径")
            job["request"] = request
            job["url"] = value
            owner_ref = weakref.ref(self)

            def changed(*args):
                owner = owner_ref()
                if _alive(owner) and not owner._closed and owner._jobs.get(job["id"]) is job:
                    owner._update_transfer(job)

            request.receivedBytesChanged.connect(changed)
            request.totalBytesChanged.connect(changed)
            request.stateChanged.connect(changed)
            request.isFinishedChanged.connect(changed)
            request.accept()
            self._update_transfer(job)
        except (ValueError, OSError, RuntimeError) as error:
            request.cancel()
            if job and job["request"] is None and request.page() is job["page"]:
                # Connect before cancellation is unnecessary here: Qt rejects
                # this request before any accept/write, so no staged bytes exist.
                job["error"] = _plain(str(error), 256)
                self._finish_without_request(job)
            else:
                self._notify("请先选择文件加入下载队列")

    def _offer_download(self, request, url):
        if request.page() is not self._page or not self._interceptor.can_offer(url):
            return
        mime = _plain(request.mimeType(), 128)
        if mime.partition(";")[0].lower() in ("text/html", "application/xhtml+xml"):
            return
        suggested = _plain(request.suggestedFileName(), 256)
        match = _FILE.search(suggested) or _FILE.search(url)
        by_mime = {"application/epub+zip": "epub", "application/pdf": "pdf", "audio/flac": "flac",
                   "audio/x-flac": "flac", "audio/mpeg": "mp3", "audio/ogg": "ogg",
                   "application/ogg": "ogg", "audio/wav": "wav", "audio/x-wav": "wav"}
        format_ = match.group(1).lower() if match else by_mime.get(mime.partition(";")[0].lower(), "")
        if not format_:
            return
        try:
            page_url = self._same_origin(self._page.url().toString(QUrl.ComponentFormattingOption.FullyEncoded))
        except ValueError:
            return
        self.download_offered.emit(dict(generation=self._generation, page_url=page_url, url=url,
            text=suggested, suggestedname=suggested, mime=mime, format=format_))

    def _finish_without_request(self, job):
        if self._jobs.get(job["id"]) is not job or job.get("retiring"):
            return
        job["retiring"] = True
        owner_ref = weakref.ref(self)

        def retired(*args):
            owner = owner_ref()
            if not _alive(owner) or owner._jobs.get(job["id"]) is not job:
                return
            owner._jobs.pop(job["id"])
            if owner._download_page is job["page"]:
                owner._download_page = None
            if not owner._jobs:
                owner._watch.stop()
            # No download ever received this staging path. Destruction of its
            # unique page additionally retires the pending request lineage.
            report = dict(ok=False, cancelled=job["cancelled"], accepted=False, job_id=job["id"],
                generation=job["generation"], state="not_accepted", path=str(job["path"]),
                url=job["url"], mime="", received_bytes=0, total_bytes=-1,
                error=job["error"], terminal_confirmed=True)
            owner.transfer_finished.emit(job["id"], report)
            if owner._closing and not owner._jobs:
                owner._teardown()

        page = job["page"]
        if _alive(page):
            page.destroyed.connect(retired)
            page.deleteLater()
        else:
            retired()

    def _update_transfer(self, job):
        request = job["request"]
        if self._jobs.get(job["id"]) is not job or not _alive(request) or job.get("updating"):
            return
        job["updating"] = True
        try:
            self._update_transfer_once(job, request)
        finally:
            job["updating"] = False

    def _update_transfer_once(self, job, request):
        received, total = request.receivedBytes(), request.totalBytes()
        if received > job["maximum"] or total > job["maximum"]:
            job["error"] = "来源文件超过本次下载大小上限"
            job["cancelled"] = True
            request.cancel()
        self.transfer_progress.emit(job["id"], min(max(0, received), 2147483647),
                                    min(total, 2147483647) if total >= 0 else -1)
        if not request.isFinished():
            if request.state().name == "DownloadInterrupted":
                job["error"] = job["error"] or "来源下载中断，请重新连接后重试"
                job["cancelled"] = True
                request.cancel()
            return
        state = request.state().name
        ok = state == "DownloadCompleted" and not job["cancelled"] and not job["error"]
        error = job["error"]
        if ok:
            try:
                directory_stat = job["directory"].lstat()
                file_stat = job["path"].lstat()
                if ((directory_stat.st_dev, directory_stat.st_ino) != job["directory_identity"]
                        or stat.S_ISLNK(directory_stat.st_mode) or getattr(directory_stat, "st_file_attributes", 0) & 0x400
                        or not stat.S_ISREG(file_stat.st_mode) or getattr(file_stat, "st_file_attributes", 0) & 0x400
                        or file_stat.st_size != received or received < 1 or received > job["maximum"]
                        or Path(request.downloadDirectory()).resolve() != job["directory"]
                        or request.downloadFileName() != job["name"]):
                    raise ValueError
            except (OSError, ValueError):
                ok, error = False, "浏览器下载暂存文件与任务记录不一致"
        if not ok and not error:
            error = "下载已取消" if job["cancelled"] else "来源未完成文件下载"
        report = dict(ok=ok, cancelled=job["cancelled"], accepted=True, job_id=job["id"], generation=job["generation"],
            state=state, path=str(job["path"]), url=job["url"], mime=_plain(request.mimeType(), 128),
            received_bytes=received, total_bytes=total, error=error, terminal_confirmed=True)
        self._jobs.pop(job["id"])
        if self._download_page is job["page"]:
            self._download_page = None
        if not self._jobs:
            self._watch.stop()
        request.deleteLater()
        if _alive(job["page"]):
            job["page"].deleteLater()
        self.transfer_finished.emit(job["id"], report)
        if self._closing and not self._jobs:
            self._teardown()

    def _watch_transfer(self):
        if not self._jobs:
            self._watch.stop()
        for job in tuple(self._jobs.values()):
            if job["request"] is not None:
                self._update_transfer(job)
            elif time.monotonic() - job["started"] > 25:
                job["error"] = "来源未开始文件传输，请重新读取详情"
                self._finish_without_request(job)

    def cancel_transfer(self, job_id):
        self._thread()
        job = self._jobs.get(job_id)
        if not job:
            return False
        job["cancelled"] = True
        if job["request"] is not None:
            job["request"].cancel()
            self._update_transfer(job)
        else:
            job["error"] = "下载已取消"
            self._finish_without_request(job)
        return True

    def close_connection(self):
        self._thread()
        if self._closed or self._closing:
            return
        self._closing = True
        self._generation += 1
        if self._jobs:
            for job_id in tuple(self._jobs):
                self.cancel_transfer(job_id)
        else:
            self._teardown()

    def _teardown(self):
        if self._closed or self._jobs:
            return
        self._closed = True
        self._watch.stop()
        view, profile = self._view, self._profile
        self._view = self._page = self._download_page = self._profile = self._interceptor = None
        if view is not None and _alive(view):
            view.hide()
            self._layout.removeWidget(view)
            view.deleteLater()
        if profile is not None and _alive(profile):
            profile.deleteLater()
        else:
            self._emit_closed()

    @staticmethod
    def _profile_gone(owner_ref):
        owner = owner_ref()
        if _alive(owner):
            owner._emit_closed()

    def _emit_closed(self):
        if not self._closed_emitted:
            self._closed_emitted = True
            self.closed.emit()

    def closeEvent(self, event):  # noqa: N802
        self.close_connection()
        if not self._closed:
            event.ignore()
        else:
            super().closeEvent(event)


__all__ = ["BrowserConnectionWidget"]
