"""Explicit browser-source connections and their single-Scheduler pipe broker.

Profiles and remote file addresses remain in this GUI owner.  The ordinary
worker receives only its bound opaque grant and a short-lived local endpoint.
Nothing in this module imports WebEngine or reads a profile until the user
opens a configured source.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import copy
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import secrets
import stat
import threading
import time
import weakref
from urllib.parse import unquote, urlsplit, urlunsplit

from PySide6.QtCore import QObject, QTimer, Signal, Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit,
                              QListWidget, QPushButton, QVBoxLayout)

from ..core.audio_quality import AudioQuality
from ..core.collection_connection import (ConnectionPreset, ConnectionSelection, connection_from_spec,
    connection_file_allowed, connection_file_policy_digest, connection_intent_digest,
    connection_origin, connection_output_path,
    connection_presets, create_connection_spec)
from ..core.errors import UnsupportedError
from . import icons

MAX_OFFERS = 64
MAX_CHANNELS = 4
OFFER_SECONDS = 900.0
SESSION_SECONDS = 3600.0
CHANNEL_CONNECT_SECONDS = 30.0
_KEEPERS = set()
_STAGE = re.compile(r"\.og-connection-[0-9a-f]{32}\Z")
_FORMATS = {"music": ("flac", "wav", "mp3", "m4a", "aac", "ogg", "opus", "aiff", "weba", "alac"),
            "ebooks": ("epub", "pdf")}


def _alive(value):
    if value is None:
        return False
    try:
        import shiboken6
        return shiboken6.isValid(value)
    except RuntimeError:
        return False


def _text(value, maximum=1024):
    return re.sub(r"[\x00-\x1f\x7f]", " ", str(value or ""))[:maximum].strip()


def _selection_title(link, file_url):
    """Choose display metadata without persisting a download locator as text."""
    url_pattern = re.compile(r"(?:[a-z][a-z0-9+.-]*://|https?%3a(?:/|%2f){2}|www\.)", re.I)
    parsed = urlsplit(file_url)
    relative = urlunsplit(("", "", parsed.path, parsed.query, ""))
    locators = (file_url, unquote(file_url)) + ((relative, unquote(relative)) if relative not in ("", "/") else ())
    if parsed.query:
        # A page can display the exact query locator without its origin or
        # leading slash. Keep ordinary filenames without a query usable.
        query_forms = (relative.lstrip("/"), parsed.path.rsplit("/", 1)[-1] + "?" + parsed.query)
        locators += tuple(view for value in query_forms for view in (value, unquote(value)))

    def safe(value, *, filename=False):
        # Check the complete bounded input before display truncation. A URL
        # hidden in a long label must not survive as a shortened secret.
        if type(value) is not str or not value or len(value) > 4096:
            return ""
        decoded = unquote(value)
        views = (value, decoded, re.sub(r"[\s\x00-\x1f\x7f]+", "", decoded))
        if any(url_pattern.search(view) or any(locator and locator in view for locator in locators)
               for view in views):
            return ""
        if filename:
            # A suggested filename is useful only as a single safe leaf, never
            # as a basename extracted from a signed URL or a path.
            if (value != value.strip() or len(value) > 255 or value in (".", "..")
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)
                    or any(char in value or char in decoded for char in "/\\:?#")
                    or re.search(r"%(?:2f|5c|3a|3f|23|00|0a|0d)", decoded, re.I)):
                return ""
        return _text(value, 255 if filename else 1024)

    return safe(link.get("text")) or safe(link.get("suggestedname"), filename=True) or "来源文件"


def _safe_page(value, origin):
    if connection_origin(value) != origin:
        raise ValueError("来源页面不属于所选会话")
    parts = urlsplit(value)
    path = parts.path or "/"
    host = (parts.hostname or "").lower()
    # Only known public catalogue paths may enter persistent task metadata.
    # A signed path, private account route or download endpoint stays in RAM.
    if host == "archive.org":
        match = re.fullmatch(r"/details/([A-Za-z0-9][A-Za-z0-9_.-]{0,159})(?:/.*)?", path)
        path = "/details/" + match[1] if match else "/"
    elif host == "commons.wikimedia.org":
        path = path if path.startswith("/wiki/File:") and len(path) <= 2048 else "/"
    elif host == "z-lib.id":
        # Current catalogue URLs are /book/<slug> (e.g. /book/python-534152);
        # the older /book/<numeric>/<hash> form is still recognised.
        match = re.fullmatch(r"/book/([0-9]{1,20})/([A-Za-z0-9]{3,128})(?:/.*)?", path)
        if match:
            path = "/book/" + match[1] + "/" + match[2]
        else:
            match = re.fullmatch(r"/book/([A-Za-z0-9][A-Za-z0-9_-]{0,199})(?:/.*)?", path)
            path = "/book/" + match[1] if match else "/"
    elif host == "musopen.org":
        match = re.fullmatch(r"/music/(?:[0-9]+-[A-Za-z0-9-]+/?)?", path)
        path = match[0] if match else "/"
    else:
        path = "/"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _regular_directory(path):
    value = path.lstat()
    if (not stat.S_ISDIR(value.st_mode) or path.is_symlink()
            or getattr(value, "st_file_attributes", 0) & 0x400):
        raise ValueError("临时目录不是独立普通目录")
    return value.st_dev, value.st_ino


def _same_spec(first, second):
    return first.to_dict() == second.to_dict()


def _spec_fingerprint(spec):
    return json.dumps(spec.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass
class _Offer:
    selection: ConnectionSelection
    url: str = field(repr=False)
    session_id: str
    spec: object = None
    spec_fingerprint: str = ""
    running: bool = False
    revoked: bool = False
    owner_guard: object = None


@dataclass
class _Channel:
    id: str
    endpoint: str = field(repr=False)
    nonce: str = field(repr=False)
    offer: _Offer = field(repr=False)
    spec_fingerprint: str
    owner_guard: object = field(repr=False)
    listener: object = field(repr=False)
    deadline: float
    stop: threading.Event = field(default_factory=threading.Event, repr=False)
    accepted: threading.Event = field(default_factory=threading.Event, repr=False)
    closed: threading.Event = field(default_factory=threading.Event, repr=False)
    accept_thread: object = field(default=None, repr=False)
    client_thread: object = field(default=None, repr=False)
    shutdown_thread: object = field(default=None, repr=False)
    connection: object = field(default=None, repr=False)
    listener_closed: bool = False


@dataclass
class _Session:
    preset: object
    browser: object
    dialog: object
    request_id: int
    expires_at: float
    hidden: bool = False
    closing: bool = False
    closed: bool = False


@dataclass
class _Job:
    task_id: str
    grant_id: str
    offer: _Offer = field(repr=False)
    directory: Path
    path: Path
    directory_identity: tuple
    maximum: int
    channel: object = field(default=None, repr=False)
    browser_id: str = ""
    events: queue.Queue = field(default_factory=lambda: queue.Queue(maxsize=64))
    terminal: threading.Event = field(default_factory=threading.Event)
    broker_owns_stage: bool = True
    disconnected: bool = False
    cancelled: bool = False
    started: bool = False
    completed_offered: bool = False
    released: bool = False

    def __post_init__(self):
        if not self.browser_id:
            self.browser_id = self.channel.id if self.channel is not None else self.task_id


class _SourceDialog(QDialog):
    def __init__(self, manager, kind, request_id, preset_id, lossless_only):
        super().__init__(None)
        self._manager = weakref.ref(manager)
        self.kind, self.request_id = kind, request_id
        self.lossless_only = lossless_only
        self.session_id = ""
        self._links = []
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setWindowTitle("更多来源 · 独立会话")
        self.resize(1040, 800)
        layout = QVBoxLayout(self)
        self.source_combo = QComboBox(self)
        presets = manager._presets(kind)
        for preset in presets:
            self.source_combo.addItem(preset.name, preset.id)
        index = self.source_combo.findData(preset_id)
        if index >= 0:
            self.source_combo.setCurrentIndex(index)
        row = QHBoxLayout()
        row.addWidget(self.source_combo, 1)
        self.open_button = QPushButton("打开来源", self)
        self.login_button = QPushButton("登录 / 连接", self)
        row.addWidget(self.open_button)
        row.addWidget(self.login_button)
        layout.addLayout(row)
        self.description = QLabel(self)
        self.description.setTextFormat(Qt.PlainText)
        self.description.setWordWrap(True)
        layout.addWidget(self.description)
        self.address = QLineEdit(self)
        self.address.setAccessibleName("此来源的作品或下载详情页地址")
        self.address.addAction(icons.icon("paste", role="muted"), QLineEdit.LeadingPosition)
        self.go_button = QPushButton("前往", self)
        self.collect_button = QPushButton("读取本页文件", self)
        address_row = QHBoxLayout()
        address_row.addWidget(self.address, 1)
        address_row.addWidget(self.go_button)
        address_row.addWidget(self.collect_button)
        layout.addLayout(address_row)
        self.browser_host = QVBoxLayout()
        layout.addLayout(self.browser_host, 1)
        self.links = QListWidget(self)
        self.links.setMaximumHeight(140)
        layout.addWidget(self.links)
        format_row = QHBoxLayout()
        format_row.addWidget(QLabel("所选文件格式", self))
        self.format_combo = QComboBox(self)
        for value in _FORMATS[kind]:
            self.format_combo.addItem(value.upper(), value)
        format_row.addWidget(self.format_combo)
        self.offer_button = QPushButton("选择文件并加入下载…", self)
        self.offer_button.setEnabled(False)
        format_row.addWidget(self.offer_button, 1)
        layout.addLayout(format_row)
        self.status = QLabel("此窗口使用独立临时会话和系统网络。", self)
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.source_combo.currentIndexChanged.connect(self._selected_source)
        self.open_button.clicked.connect(self._open)
        self.login_button.clicked.connect(lambda: self._open(login=True))
        self.go_button.clicked.connect(self._go)
        self.address.returnPressed.connect(self._go)
        self.collect_button.clicked.connect(self._collect)
        self.links.currentRowChanged.connect(self._selected_link)
        self.offer_button.clicked.connect(self._offer)
        self._selected_source()

    def _owner(self):
        owner = self._manager()
        return owner if _alive(owner) else None

    def _selected_source(self, *_):
        owner = self._owner()
        if owner is None:
            return
        preset = next((p for p in owner._presets(self.kind)
                       if p.id == self.source_combo.currentData()), None)
        if preset is not None:
            self.description.setText(preset.description + (" 域名身份未独立确认，请自行决定是否连接。" if not preset.identity_verified else ""))

    def _open(self, *_args, login=False):
        owner = self._owner()
        if owner is not None:
            owner._open_preset(self, self.source_combo.currentData(), login=login)

    def _go(self):
        owner = self._owner()
        if owner is None or not self.session_id:
            return
        session = owner._sessions.get(self.session_id)
        if session is not None:
            try:
                session.browser.navigate(self.address.text())
            except (ValueError, RuntimeError):
                self.status.setText("请在当前来源中打开作品页面，或重新连接该来源。")

    def _collect(self):
        owner = self._owner()
        session = owner._sessions.get(self.session_id) if owner and self.session_id else None
        if session is not None:
            try:
                session.browser.collect_links()
            except (ValueError, RuntimeError):
                self.status.setText("当前来源页面尚不可读取，请先打开来源。")

    def show_links(self, payload):
        if not isinstance(payload, dict):
            return
        self._links = list(payload.get("links", ()))[:128]
        self.links.clear()
        for link in self._links:
            self.links.addItem(_text(link.get("text") or link.get("suggestedname") or link.get("url"), 512))
        if payload.get("page_url"):
            self.address.setText(_text(payload["page_url"], 16384))
        self.status.setText(f"发现 {len(self._links)} 个文件候选，请明确选择格式后加入队列。" if self._links else "当前页没有可保存的文件，请打开作品的详情或下载页面。")
        if self._links:
            self.links.setCurrentRow(0)

    def add_download_offer(self, payload):
        if not isinstance(payload, dict):
            return
        self._links = [payload]
        self.links.clear()
        self.links.addItem(_text(payload.get("text") or payload.get("suggestedname") or "来源下载文件", 512))
        self.links.setCurrentRow(0)
        self.status.setText("来源已提供文件。选择实际格式，再确认加入软件队列。")

    def _selected_link(self, row):
        valid = 0 <= row < len(self._links)
        self.offer_button.setEnabled(valid)
        if valid:
            link = self._links[row]
            value = _text(link.get("format"), 24).lower().lstrip(".")
            if not value:
                value = Path(unquote(urlsplit(str(link.get("url", ""))).path)).suffix.lower().lstrip(".")
            index = self.format_combo.findData(value)
            if index >= 0:
                self.format_combo.setCurrentIndex(index)

    def _offer(self):
        row = self.links.currentRow()
        owner = self._owner()
        if owner is not None and 0 <= row < len(self._links):
            owner._offer_link(self, self._links[row], self.format_combo.currentData())

    def closeEvent(self, event):
        owner = self._owner()
        if owner is not None:
            owner.cancel_request(self.request_id)
        event.accept()

    def reject(self):
        owner = self._owner()
        if owner is not None:
            owner.cancel_request(self.request_id)
        self.hide()


class CollectionConnectionManager(QObject):
    selection_ready = Signal(object)
    notice = Signal(str)
    _start_requested = Signal(object)
    _cancel_requested = Signal(object)

    def __init__(self, parent=None, *, browser_factory=None, _preset_provider=None):
        # A closing MainWindow must not destroy a live Chromium download.
        super().__init__(None)
        self._parent_ref = weakref.ref(parent) if parent is not None else lambda: None
        self._browser_factory = browser_factory
        if _preset_provider is not None and not callable(_preset_provider):
            raise TypeError("预置来源提供者必须为可信可调用对象")
        self._preset_provider = _preset_provider
        self._lock = threading.RLock()
        self._sessions, self._offers, self._jobs, self._dialogs = {}, {}, {}, {}
        self._retained_stages = {}
        self._connections = set()
        self._owner_guard_factory = None
        self._request_seq = 0
        self._valid_requests = set()
        self._channels = {}
        self._stop = threading.Event()
        self._closing = False
        self.close_outcome = "open"
        self._start_requested.connect(self._start_job, Qt.QueuedConnection)
        self._cancel_requested.connect(self._cancel_job, Qt.QueuedConnection)
        self._expiry_timer = QTimer(self)
        self._expiry_timer.setInterval(1000)
        self._expiry_timer.timeout.connect(self._expire)

    @property
    def physical_active_count(self):
        with self._lock:
            return (len(self._jobs) + sum(not session.closed for session in self._sessions.values())
                + sum(not channel.closed.is_set() for channel in self._channels.values())
                + sum(bool(thread and thread.is_alive()) for channel in self._channels.values()
                      for thread in (channel.accept_thread, channel.client_thread, channel.shutdown_thread)))

    def _presets(self, kind):
        """Use the fixed product presets, or an explicitly injected trusted fixture.

        No configuration file or webpage can set this dependency. In production
        Main never supplies it; controlled selfchecks can supply their one
        nonce-bound loopback source without changing the public source policy.
        """
        if type(kind) is not str or kind not in _FORMATS:
            raise ValueError("未知连接类型")
        provider = self._preset_provider or connection_presets
        values = provider(kind)
        if type(values) is not tuple or len(values) > 32 or kind not in _FORMATS:
            raise ValueError("预置来源集合无效")
        ids = set()
        for preset in values:
            if (type(preset) is not ConnectionPreset or preset.kind != kind
                    or type(preset.id) is not str or type(preset.provider_id) is not str
                    or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", preset.id)
                    or preset.id in ids
                    or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", preset.provider_id)
                    or type(preset.requires_login) is not bool or type(preset.identity_verified) is not bool):
                raise ValueError("预置来源描述无效")
            for value, maximum in ((preset.name, 256), (preset.description, 2048),
                                   (preset.homepage, 4096), (preset.login_url, 4096)):
                if (type(value) is not str or not value or len(value) > maximum
                        or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                    raise ValueError("预置来源文本无效")
            if connection_origin(preset.homepage) != connection_origin(preset.login_url):
                raise ValueError("预置登录页面不属于来源")
            ids.add(preset.id)
        return values

    @property
    def owner_guard_factory(self):
        return self._owner_guard_factory

    @owner_guard_factory.setter
    def owner_guard_factory(self, value):
        if value is not None and not callable(value):
            raise TypeError("来源任务所有权工厂必须为可调用对象")
        self._owner_guard_factory = value

    @property
    def retained_stages(self):
        with self._lock:
            return tuple(dict(value) for value in self._retained_stages.values())

    @staticmethod
    def _owner_current(offer):
        try:
            return callable(offer.owner_guard) and offer.owner_guard() is True
        except Exception:
            return False

    @staticmethod
    def _guard_current(guard):
        # Scheduler callbacks may take their own lock. Never invoke one while
        # holding this manager's lock, including during an IPC claim.
        try:
            return callable(guard) and guard() is True
        except Exception:
            return False

    def _job_current(self, job):
        channel = job.channel
        guard = channel.owner_guard if channel is not None else job.offer.owner_guard
        if not self._guard_current(guard):
            return False
        with self._lock:
            return bool(not self._closing and not job.cancelled and not job.offer.revoked
                and (channel is None or (not channel.stop.is_set()
                    and self._channels.get(channel.id) is channel)))

    def open_source(self, *, kind, provider_id="", lossless_only=False):
        if self._closing:
            raise UnsupportedError("来源连接正在关闭")
        presets = self._presets(kind)
        if type(lossless_only) is not bool or kind == "ebooks" and lossless_only:
            raise UnsupportedError("来源会话音质选择无效")
        if provider_id and provider_id not in {p.id for p in presets}:
            raise UnsupportedError("来源连接不在内置允许列表中")
        self._request_seq += 1
        request_id = self._request_seq
        self._valid_requests.add(request_id)
        dialog = None
        try:
            dialog = _SourceDialog(self, kind, request_id, provider_id, lossless_only)
            self._dialogs[request_id] = dialog
            dialog.show()
            if provider_id:
                QTimer.singleShot(0, dialog._open)
            self._expiry_timer.start()
        except BaseException:
            self.cancel_request(request_id)
            if dialog is not None and _alive(dialog):
                dialog.hide()
                dialog.deleteLater()
            raise
        return request_id

    def _open_preset(self, dialog, preset_id, *, login=False):
        if self._closing or dialog.request_id not in self._valid_requests:
            return
        preset = next((p for p in self._presets(dialog.kind) if p.id == preset_id), None)
        if preset is None:
            return
        if dialog.session_id:
            previous = self._sessions.get(dialog.session_id)
            if (previous is not None and previous.preset.id == preset_id
                    and not previous.closing and not previous.closed and _alive(previous.browser)):
                previous.browser.navigate(preset.login_url if login else preset.homepage)
                return
            self._hide_session(dialog.session_id, hide_dialog=False)
        factory = self._browser_factory
        if factory is None:
            from .collection_connection_browser import BrowserConnectionWidget
            factory = BrowserConnectionWidget
        browser = None
        session_id = ""
        try:
            browser = factory(preset, parent=dialog)
            session_id = secrets.token_hex(16)
            session = _Session(preset, browser, dialog, dialog.request_id, time.monotonic() + SESSION_SECONDS)
            with self._lock:
                self._sessions[session_id] = session
            dialog.session_id = session_id
            dialog._links = []
            dialog.links.clear()
            dialog.offer_button.setEnabled(False)
            dialog.browser_host.addWidget(browser)
            browser.links_ready.connect(lambda payload, sid=session_id: self._links_ready(sid, payload))
            browser.notice.connect(self.notice)
            browser.notice.connect(dialog.status.setText)
            browser.transfer_progress.connect(self._transfer_progress)
            browser.transfer_finished.connect(self._transfer_finished)
            browser.closed.connect(lambda sid=session_id: self._session_closed(sid))
            if hasattr(browser, "download_offered"):
                browser.download_offered.connect(lambda payload, sid=session_id: self._links_ready(sid, payload, native=True))
            browser.navigate(preset.login_url if login else preset.homepage)
            dialog.address.setText(preset.login_url if login else preset.homepage)
            dialog.show()
        except (ImportError, OSError, ValueError, RuntimeError):
            if session_id:
                session = self._sessions.get(session_id)
                if session is not None:
                    session.closing = True
            if browser is not None and _alive(browser):
                try:
                    browser.close_connection()
                except (OSError, ValueError, RuntimeError):
                    # Keep the tracked session until its actual closed signal;
                    # never forget a partially constructed live profile.
                    pass
            message = "浏览器连接组件不可用，请使用完整版；公开来源的普通下载不受影响。"
            # Closing an unavailable browser may synchronously hide its dialog.
            # Main must still receive the fixed, credential-free explanation.
            if _alive(self):
                self.notice.emit(message)
            if _alive(dialog) and _alive(dialog.status):
                dialog.status.setText(message)

    def _links_ready(self, session_id, payload, *, native=False):
        with self._lock:
            session = self._sessions.get(session_id)
        if (self._closing or session is None or session.closing or session.closed
                or session.request_id not in self._valid_requests or not isinstance(payload, dict)
                or session.dialog.session_id != session_id or not _alive(session.browser)):
            return
        generation = payload.get("generation")
        if type(generation) is not int or generation != session.browser.generation:
            return
        if native:
            session.dialog.add_download_offer(dict(payload, generation=generation))
        else:
            links = payload.get("links", ())
            if not isinstance(links, (list, tuple)):
                return
            clean = [dict(link, generation=generation,
                          page_url=link.get("page_url") or payload.get("page_url", ""))
                     for link in links[:128] if isinstance(link, dict)]
            session.dialog.show_links(dict(payload, links=clean))

    def _offer_link(self, dialog, link, format):
        session = self._sessions.get(dialog.session_id)
        if (session is None or session.closing or dialog.request_id not in self._valid_requests
                or session.expires_at <= time.monotonic() or len(self._offers) >= MAX_OFFERS):
            self.notice.emit("来源会话不可用或候选过多，请重新打开来源。")
            return
        try:
            origin = connection_origin(session.preset.homepage)
            url = str(link.get("url", ""))
            if not connection_file_allowed(session.preset, url) or urlsplit(url).fragment:
                raise ValueError
            if "generation" in link and link["generation"] != session.browser.generation:
                raise ValueError
            source = _safe_page(str(link.get("page_url") or dialog.address.text()), origin)
            title = _selection_title(link, url)
            item_id = hashlib.sha256(source.encode("utf-8")).hexdigest()
            # Query parameters can select a different file. Keep the complete
            # explicitly selected locator in RAM and persist only its opaque
            # identity; generic sources cannot safely guess signature fields.
            option_id = hashlib.sha256((url + "\0" + format).encode("utf-8")).hexdigest()
            quality = AudioQuality(codec="flac", container="flac", lossless=True,
                label="来源声明 FLAC，文件将在保存前核验") if format == "flac" else None
            if dialog.lossless_only and quality is None:
                self.notice.emit("仅无损模式需要可核验的FLAC版本；请另选文件或返回音乐页更改音质策略。")
                return
            selection = ConnectionSelection(kind=dialog.kind, provider_id=session.preset.provider_id,
                item_id=item_id, option_id=option_id, title=title, format=format,
                mime=_text(link.get("mime"), 128).partition(";")[0].lower(),
                quality=quality, lossless_only=dialog.lossless_only, source_url=source, origin=origin,
                connection_id=dialog.session_id, grant_id=secrets.token_hex(16),
                request_id=dialog.request_id, generation=session.browser.generation,
                expires_at=min(session.expires_at, time.monotonic() + OFFER_SECONDS), spec_id=secrets.token_hex(16),
                file_policy_digest=connection_file_policy_digest(session.preset))
        except (ValueError, TypeError):
            self.notice.emit("这个候选不是来源会话内可重放的受支持文件，请重新选择。")
            return
        with self._lock:
            self._offers[selection.grant_id] = _Offer(selection, url, dialog.session_id)
        self.selection_ready.emit(selection)

    def is_selection_current(self, selection):
        if not isinstance(selection, ConnectionSelection) or self._closing:
            return False
        with self._lock:
            offer = self._offers.get(selection.grant_id)
            session = self._sessions.get(selection.connection_id)
            return bool(offer and not offer.revoked and offer.selection == selection and session and not session.closing
                and selection.request_id in self._valid_requests and selection.expires_at > time.monotonic()
                and session.expires_at > time.monotonic() and _alive(session.browser)
                and session.browser.generation == selection.generation
                and selection.file_policy_digest == connection_file_policy_digest(session.preset))

    def preview_spec(self, selection, out_dir, *, options=None, ffmpeg=None, proxy=None):
        if not self.is_selection_current(selection):
            raise UnsupportedError("来源选择已过期或页面发生变化，请重新选择文件")
        return create_connection_spec(selection, out_dir, selected=True, options=options, ffmpeg=ffmpeg, proxy=proxy)

    def output_path(self, spec):
        return connection_output_path(spec)

    def create_spec(self, selection, out_dir, *, selected=False, options=None, ffmpeg=None, proxy=None):
        if selected is not True:
            raise UnsupportedError("请先明确确认会话文件下载")
        spec = self.preview_spec(selection, out_dir, options=options, ffmpeg=ffmpeg, proxy=proxy)
        with self._lock:
            offer = self._offers.get(selection.grant_id)
            if offer is None or offer.revoked or offer.running or not self.is_selection_current(selection):
                raise UnsupportedError("来源选择已失效")
            fingerprint = _spec_fingerprint(spec)
            if offer.spec is not None and offer.spec_fingerprint != fingerprint:
                raise UnsupportedError("下载设置已改变，请重新选择")
            # Scheduler may refresh or a caller may mutate its own spec. The
            # grant must retain the exact originally confirmed snapshot.
            offer.spec = copy.deepcopy(spec)
            offer.spec_fingerprint = fingerprint
        self._expiry_timer.start()
        return spec

    def admission_result(self, spec, created):
        if created is not True:
            self.revoke(spec)

    def discard_selection(self, selection):
        if not isinstance(selection, ConnectionSelection):
            return
        with self._lock:
            offer = self._offers.get(selection.grant_id)
            if offer and offer.selection == selection and offer.spec is None and not offer.running:
                self._offers.pop(selection.grant_id, None)

    def revoke(self, spec):
        try:
            intent = connection_from_spec(spec)
        except (ValueError, TypeError):
            return
        if intent is None:
            return
        with self._lock:
            offer = self._offers.get(intent["grant_id"])
            if offer is None or offer.selection.spec_id != spec.id:
                return
            offer.revoked = True
            jobs = tuple(job for job in self._jobs.values() if job.offer is offer)
            channels = tuple(channel for channel in self._channels.values() if channel.offer is offer)
            if not offer.running:
                self._offers.pop(intent["grant_id"], None)
        for channel in channels:
            self._request_channel_stop(channel)
        for job in jobs:
            self._cancel_requested.emit(job)

    def worker_environment(self, spec):
        intent = connection_from_spec(spec)
        if intent is None:
            return {}
        factory = self._owner_guard_factory
        if not callable(factory):
            raise UnsupportedError("来源任务缺少有效的队列所有权绑定")
        try:
            owner_guard = factory(spec)
            if not self._guard_current(owner_guard):
                raise ValueError
        except Exception:
            raise UnsupportedError("来源任务已取消或发生变化，请重新确认") from None
        with self._lock:
            offer = self._offers.get(intent["grant_id"])
            session = self._sessions.get(intent["connection_id"])
            if (self._closing or offer is None or offer.revoked or offer.spec is None
                    or offer.spec_fingerprint != _spec_fingerprint(spec) or session is None or session.closing
                    or session.closed or offer.selection.expires_at <= time.monotonic() or offer.running):
                raise UnsupportedError("来源会话已失效，请重新连接后选择文件")
            self._prune_channels_locked()
            if len(self._channels) >= MAX_CHANNELS:
                raise UnsupportedError("来源连接正在使用或回收，请稍后重试")
            if os.name != "nt":
                raise UnsupportedError("来源连接只支持Windows本机命名管道")
            from multiprocessing.connection import Listener
            token = secrets.token_hex(16)
            endpoint = "\\\\.\\pipe\\og-collection-" + token
            nonce = secrets.token_hex(32)
            listener = None
            channel = None
            try:
                listener = Listener(endpoint, family="AF_PIPE", authkey=None)
                channel = _Channel(token, endpoint, nonce, offer, offer.spec_fingerprint,
                                   owner_guard, listener, time.monotonic() + CHANNEL_CONNECT_SECONDS)
                channel.accept_thread = threading.Thread(target=self._accept_channel, args=(channel,),
                                                        name="og-connection-accept", daemon=False)
                self._channels[token] = channel
                _KEEPERS.add(self)
                # Register and start atomically with respect to close(). No
                # untracked handler may start after the manager reports closed.
                channel.accept_thread.start()
            except BaseException:
                if channel is not None:
                    channel.stop.set()
                    if channel.accept_thread is not None and channel.accept_thread.ident is not None:
                        # Preserve the owner if Thread.start partly succeeded.
                        self._request_channel_stop(channel)
                    else:
                        try:
                            if listener is not None:
                                listener.close()
                        except (OSError, ValueError):
                            pass
                        else:
                            channel.listener_closed = True
                            channel.closed.set()
                            self._channels.pop(token, None)
                elif listener is not None:
                    listener.close()
                raise
        # owner_guard belongs to Scheduler and must run outside our lock.
        if not self._guard_current(owner_guard):
            self._request_channel_stop(channel)
            raise UnsupportedError("来源任务已取消或发生变化，请重新确认")
        with self._lock:
            if self._closing or channel.stop.is_set() or offer.revoked:
                self._request_channel_stop(channel)
                raise UnsupportedError("来源会话已失效，请重新连接后选择文件")
        return {"COZONE_COLLECTION_PIPE": endpoint, "COZONE_COLLECTION_NONCE": nonce}

    def _prune_channels_locked(self):
        for token, channel in tuple(self._channels.items()):
            threads = (channel.accept_thread, channel.client_thread, channel.shutdown_thread)
            if channel.closed.is_set() and not any(thread and thread.is_alive() for thread in threads):
                self._channels.pop(token, None)

    def _close_channel_listener(self, channel):
        try:
            channel.listener.close()
        except (OSError, ValueError):
            return False
        with self._lock:
            channel.listener_closed = True
        return True

    def _accept_channel(self, channel):
        connection = None
        dispatched = False
        try:
            connection = channel.listener.accept()
            with self._lock:
                channel.accepted.set()
                if self._closing or channel.stop.is_set() or self._channels.get(channel.id) is not channel:
                    return
                thread = threading.Thread(target=self._client, args=(connection, channel),
                                          name="og-connection-client", daemon=False)
                channel.connection = connection
                channel.client_thread = thread
                self._connections.add(connection)
                # The handler is visible and started before accept can finish.
                thread.start()
                dispatched = True
        except (OSError, EOFError, ValueError, RuntimeError):
            pass
        finally:
            self._close_channel_listener(channel)
            if connection is not None and not dispatched:
                try:
                    connection.close()
                except OSError:
                    pass
                with self._lock:
                    self._connections.discard(connection)
                    channel.connection = None
            if not dispatched:
                self._request_channel_stop(channel)

    def _channel_current(self, channel):
        if not self._guard_current(channel.owner_guard):
            return False
        with self._lock:
            offer = channel.offer
            session = self._sessions.get(offer.session_id)
            return bool(not self._closing and not channel.stop.is_set()
                and self._channels.get(channel.id) is channel and not offer.revoked
                and self._offers.get(offer.selection.grant_id) is offer
                and offer.spec is not None and offer.spec_fingerprint == channel.spec_fingerprint
                and session is not None and not session.closing and not session.closed)

    def _client(self, connection, channel):
        job = None
        try:
            from ..core.collection_connection_ipc import authenticate_server, receive_message, send_message
            authenticate_server(connection, bytes.fromhex(channel.nonce), timeout=2, cancel=channel.stop.is_set)
            hello = receive_message(connection, timeout=5, cancel=channel.stop.is_set)
            if hello["t"] != "hello":
                raise ValueError
            job = self._claim_job(hello, channel)
            if job is None:
                send_message(connection, {"v": 1, "t": "error", "code": "expired", "message": "来源会话已失效，请重新连接"})
                return
            # Establish protocol order before the GUI can synchronously emit
            # an error or a terminal result from start_transfer.
            send_message(connection, {"v": 1, "t": "ready"})
            self._start_requested.emit(job)
            deadline = time.monotonic() + 3600
            while time.monotonic() < deadline:
                if not self._job_current(job) and not job.cancelled:
                    job.cancelled = True
                    self._cancel_requested.emit(job)
                try:
                    event = job.events.get(timeout=0.05)
                except queue.Empty:
                    event = None
                if event is not None:
                    send_message(connection, event)
                    if event["t"] in ("error", "cancelled"):
                        break
                if connection.poll(0):
                    message = receive_message(connection, timeout=2)
                    if message["t"] == "cancel":
                        job.cancelled = True
                        self._cancel_requested.emit(job)
                    elif (message["t"] == "claim" and job.completed_offered and job.terminal.is_set()
                            and job.broker_owns_stage and self._job_current(job)):
                        job.broker_owns_stage = False
                        send_message(connection, {"v": 1, "t": "claimed"})
                    elif message["t"] == "release" and not job.broker_owns_stage:
                        job.released = True
                        send_message(connection, {"v": 1, "t": "released"})
                        break
                    else:
                        raise ValueError
            else:
                job.cancelled = True
                self._cancel_requested.emit(job)
        except (OSError, EOFError, ValueError, RuntimeError):
            if job is not None:
                job.disconnected = True
                self._cancel_requested.emit(job)
        finally:
            try:
                connection.close()
            except OSError:
                pass
            if job is not None:
                job.disconnected = True
                if job.broker_owns_stage:
                    self._cancel_requested.emit(job)
                else:
                    if not job.released:
                        self._retain_stage(job)
                    self._release_job(job)
            with self._lock:
                self._connections.discard(connection)
                if channel.connection is connection:
                    channel.connection = None
            self._request_channel_stop(channel)

    def _claim_job(self, hello, channel=None):
        # An authenticated endpoint authorizes exactly the attempt that created
        # it. A worker cannot select another global grant through its hello.
        if channel is None or not self._channel_current(channel):
            return None
        with self._lock:
            offer = channel.offer
            if (self._closing or offer is None or offer.revoked or offer.running or offer.spec is None
                    or channel.stop.is_set() or self._channels.get(channel.id) is not channel
                    or self._offers.get(offer.selection.grant_id) is not offer
                    or hello["grant_id"] != offer.selection.grant_id
                    or offer.spec_fingerprint != channel.spec_fingerprint
                    or offer.selection.spec_id != hello["task_id"] or offer.selection.expires_at <= time.monotonic()
                    or connection_intent_digest(offer.selection) != hello["intent_digest"]
                    or any(job.task_id == hello["task_id"] for job in self._jobs.values())):
                return None
            session = self._sessions.get(offer.session_id)
            if session is None or session.closing or session.expires_at <= time.monotonic():
                return None
            if (offer.selection.file_policy_digest != connection_file_policy_digest(session.preset)
                    or not connection_file_allowed(session.preset, offer.url)):
                return None
            expected_parent = connection_output_path(offer.spec).parent
            stage = hello["stage"]
            directory, path = Path(stage["directory"]), Path(stage["path"])
            try:
                if (directory.parent.resolve(strict=True) != expected_parent.resolve(strict=True)
                        or not _STAGE.fullmatch(directory.name) or path != directory / "payload.part"
                        or any(directory.iterdir()) or stage["max_bytes"] > 1024 ** 3):
                    return None
                identity = _regular_directory(directory)
                ancestor = directory
                while ancestor != ancestor.parent:
                    _regular_directory(ancestor)
                    ancestor = ancestor.parent
            except (OSError, ValueError):
                return None
            maximum_mb = offer.spec.options.max_file_mb
            maximum = min(1024 ** 3, maximum_mb * 1024 ** 2) if maximum_mb else 1024 ** 3
            if stage["max_bytes"] != maximum:
                return None
            job = _Job(hello["task_id"], hello["grant_id"], offer, directory, path, identity, maximum,
                       channel=channel, browser_id=channel.id)
            offer.running = True
            self._jobs[job.browser_id] = job
            return job

    def _start_job(self, job):
        session = self._sessions.get(job.offer.session_id)
        if self._closing or job.cancelled or session is None or session.closing or not self._job_current(job):
            self._fail_unstarted(job, "closed")
            return
        try:
            if _regular_directory(job.directory) != job.directory_identity:
                raise ValueError
            job.started = True
            session.browser.start_transfer(job.browser_id, job.offer.url, str(job.directory), job.path.name, job.maximum)
            if not self._job_current(job):
                self._cancel_job(job)
        except (OSError, ValueError, RuntimeError):
            self._fail_unstarted(job, "refused")

    @staticmethod
    def _put(job, event):
        try:
            job.events.put_nowait(event)
        except queue.Full:
            if event["t"] != "progress":
                # Never drop terminal/ownership events behind progress samples.
                while True:
                    try:
                        job.events.get_nowait()
                    except queue.Empty:
                        break
                job.events.put_nowait(event)

    def _transfer_progress(self, task_id, received, total):
        with self._lock:
            job = self._jobs.get(task_id)
        if job is not None and not job.terminal.is_set():
            if not self._job_current(job):
                self._cancel_job(job)
                return
            self._put(job, {"v": 1, "t": "progress", "received": int(received), "total": int(total) if total and total >= received else None})

    def _transfer_finished(self, task_id, report):
        with self._lock:
            job = self._jobs.get(task_id)
        if job is None or not isinstance(report, dict) or report.get("terminal_confirmed") is not True:
            return
        job.terminal.set()
        success = (report.get("ok") is True and not job.cancelled and not job.disconnected
                   and not self._closing and self._job_current(job))
        if success:
            try:
                value = job.path.lstat()
                success = bool(_regular_directory(job.directory) == job.directory_identity
                    and str(job.path) == report.get("path") and stat.S_ISREG(value.st_mode)
                    and not job.path.is_symlink() and not (getattr(value, "st_file_attributes", 0) & 0x400)
                    and 0 < value.st_size == report.get("received_bytes") <= job.maximum)
            except (OSError, ValueError):
                success = False
        if success:
            # Native writing is terminal, but the broker retains cleanup until
            # the worker's explicit claim. It may decode only after claimed.
            job.completed_offered = True
            self._put(job, {"v": 1, "t": "completed", "received": int(report["received_bytes"])})
        else:
            self._cleanup_stage(job)
            self._put(job, {"v": 1, "t": "cancelled"} if job.cancelled or job.disconnected else
                      {"v": 1, "t": "error", "code": "network", "message": "来源文件未能完整取得，请重新打开来源"})
            if job.disconnected:
                self._release_job(job)

    def _fail_unstarted(self, job, code):
        job.terminal.set()
        self._cleanup_stage(job)
        self._put(job, {"v": 1, "t": "error", "code": code, "message": "来源会话不可用，请重新连接"})
        if job.disconnected:
            self._release_job(job)

    def _cancel_job(self, job):
        if job.terminal.is_set():
            if job.broker_owns_stage:
                self._cleanup_stage(job)
            if job.disconnected:
                self._release_job(job)
            return
        job.cancelled = True
        if not job.started:
            self._fail_unstarted(job, "cancelled")
            return
        session = self._sessions.get(job.offer.session_id)
        if session is None:
            self._fail_unstarted(job, "closed")
            return
        session.browser.cancel_transfer(job.browser_id)

    @staticmethod
    def _cleanup_stage(job):
        if not job.broker_owns_stage or not job.terminal.is_set():
            return
        try:
            if _regular_directory(job.directory) != job.directory_identity:
                return
            entries = list(job.directory.iterdir())
            if any(p.name not in ("payload.part", "payload.part.crdownload") or not p.is_file()
                   or p.is_symlink() or getattr(p.lstat(), "st_file_attributes", 0) & 0x400 for p in entries):
                return
            for path in entries:
                path.unlink()
            job.directory.rmdir()
        except (OSError, ValueError):
            pass  # preserve unexpected/uncertain files; never broaden deletion

    def _release_job(self, job):
        with self._lock:
            if self._jobs.get(job.browser_id) is job:
                self._jobs.pop(job.browser_id, None)
                job.offer.running = False
                if job.offer.revoked or job.released or self._closing:
                    self._offers.pop(job.grant_id, None)

    def _retain_stage(self, job):
        # Never delete a file possibly owned by a decoder. Keep an explicit
        # diagnostic owner instead of dropping a post-handoff interrupted path.
        with self._lock:
            self._retained_stages[job.browser_id] = {"task_id": job.task_id,
                "attempt_id": job.browser_id,
                "directory": str(job.directory), "path": str(job.path),
                "phase": "worker_handoff_without_release"}
        self.notice.emit("授权下载已中断，软件暂存文件已保留，未尝试删除或发布。")

    def _request_channel_stop(self, channel):
        """Monotonic cancellation; any physical wait runs off the GUI thread."""
        with self._lock:
            if self._channels.get(channel.id) is not channel:
                return
            channel.stop.set()
            connection = channel.connection
            jobs = tuple(job for job in self._jobs.values() if job.channel is channel)
            thread = channel.shutdown_thread
            start_cleanup = not channel.closed.is_set() and not (thread and thread.is_alive())
            if start_cleanup:
                thread = threading.Thread(target=self._stop_channel, args=(channel,),
                                          name="og-connection-stop", daemon=False)
                channel.shutdown_thread = thread
                try:
                    thread.start()
                except RuntimeError:
                    # The owned listener/connection remain registered and
                    # counted. The GUI timer can retry once thread creation is
                    # available; shutdown must not pretend they disappeared.
                    channel.shutdown_thread = None
        if connection is not None:
            try:
                connection.close()
            except (OSError, ValueError):
                pass
        for job in jobs:
            self._cancel_requested.emit(job)

    def _stop_channel(self, channel):
        """Join this attempt's accept/client, retaining failed cleanup owners."""
        from ..core.collection_connection_ipc import stop_accept_listener
        try:
            accept_thread = channel.accept_thread
            if accept_thread is not None and accept_thread.ident is not None:
                if channel.accepted.is_set() or channel.listener_closed:
                    accept_thread.join(2)
                    if accept_thread.is_alive():
                        return
                    self._close_channel_listener(channel)
                else:
                    stop_accept_listener(channel.listener, accept_thread, channel.stop,
                                         address=channel.endpoint, timeout=2)
                    with self._lock:
                        channel.listener_closed = True
            elif not self._close_channel_listener(channel):
                return
            with self._lock:
                connection = channel.connection
                client_thread = channel.client_thread
            if connection is not None:
                try:
                    connection.close()
                except (OSError, ValueError):
                    pass
            if client_thread is not None and client_thread.ident is not None:
                client_thread.join(2)
                if client_thread.is_alive():
                    return
            with self._lock:
                if channel.listener_closed:
                    channel.closed.set()
        except (OSError, ValueError, RuntimeError):
            # A live owner remains counted/kept and can be retried by _expire.
            return

    def cancel_request(self, request_id):
        self._valid_requests.discard(request_id)
        with self._lock:
            for key, offer in tuple(self._offers.items()):
                if offer.selection.request_id == request_id and offer.spec is None and not offer.running:
                    self._offers.pop(key, None)
        dialog = self._dialogs.get(request_id)
        if dialog is not None:
            dialog.hide()
        for session_id, session in tuple(self._sessions.items()):
            if session.request_id == request_id:
                self._hide_session(session_id)
        self._retire_dialog(request_id)

    def _hide_session(self, session_id, *, hide_dialog=True):
        session = self._sessions.get(session_id)
        if session is None:
            return
        session.hidden = True
        if hide_dialog and _alive(session.dialog) and session.dialog.session_id == session_id:
            session.dialog.hide()
        if _alive(session.browser):
            session.browser.hide()
        if not hide_dialog and _alive(session.browser):
            session.dialog.browser_host.removeWidget(session.browser)
            session.browser.setParent(None)
        with self._lock:
            has_reserved = any(o.session_id == session_id and o.spec is not None and not o.revoked for o in self._offers.values())
        if not has_reserved:
            session.closing = True
            if _alive(session.browser):
                session.browser.close_connection()
            else:
                self._session_closed(session_id)

    def _session_closed(self, session_id):
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return
            session.closed = True
            session.closing = True
            active = any(job.offer.session_id == session_id for job in self._jobs.values())
            if not active:
                self._sessions.pop(session_id, None)
        if not active:
            if _alive(session.dialog) and session.dialog.session_id == session_id:
                session.dialog.hide()
            if _alive(session.browser):
                session.browser.deleteLater()
        self._retire_dialog(session.request_id)

    def _retire_dialog(self, request_id):
        if request_id in self._valid_requests:
            return
        with self._lock:
            if any(s.request_id == request_id and not s.closed for s in self._sessions.values()):
                return
        dialog = self._dialogs.pop(request_id, None)
        if dialog is not None and _alive(dialog):
            dialog.hide()
            dialog.deleteLater()

    def _expire(self):
        now = time.monotonic()
        with self._lock:
            for key, offer in tuple(self._offers.items()):
                if (offer.revoked or offer.selection.expires_at <= now) and not offer.running:
                    self._offers.pop(key, None)
            active_sessions = {job.offer.session_id for job in self._jobs.values()}
            reserved_sessions = {offer.session_id for offer in self._offers.values()
                                 if offer.spec is not None and not offer.revoked}
            sessions = tuple(self._sessions.items())
            channels = tuple(self._channels.values())
        # Scheduler's guard callback takes its own lock, so run it outside our
        # lock. A stopped channel is never revived even if its offer is reused.
        for channel in channels:
            waiting_expired = not channel.accepted.is_set() and channel.deadline <= now
            if (self._closing or channel.stop.is_set() or waiting_expired
                    or not self._channel_current(channel)):
                self._request_channel_stop(channel)
        for session_id, session in sessions:
            if session.expires_at <= now:
                session.closing = True
                if _alive(session.browser):
                    session.browser.close_connection()
            if session.hidden and session_id not in reserved_sessions and session_id not in active_sessions:
                session.closing = True
            if session.closed and session_id not in active_sessions:
                with self._lock:
                    if self._sessions.get(session_id) is session:
                        self._sessions.pop(session_id, None)
                if _alive(session.browser):
                    session.browser.deleteLater()
                self._retire_dialog(session.request_id)
            elif session.closing and not session.closed and session_id not in active_sessions:
                if _alive(session.browser):
                    session.browser.close_connection()
                if _alive(session.dialog) and session.dialog.session_id == session_id:
                    session.dialog.hide()
        with self._lock:
            self._prune_channels_locked()
        if self._closing and self.physical_active_count == 0:
            self._expiry_timer.stop()
            self.close_outcome = "closed_with_retained_stage" if self._retained_stages else "closed"
            _KEEPERS.discard(self)

    def close(self):
        if self.close_outcome in ("closed", "closed_with_retained_stage") and self.physical_active_count == 0:
            return True
        with self._lock:
            self._closing = True
        self.close_outcome = "closing"
        _KEEPERS.add(self)
        self._valid_requests.clear()
        with self._lock:
            for offer in self._offers.values():
                offer.revoked = True
            jobs = tuple(self._jobs.values())
            channels = tuple(self._channels.values())
            sessions = tuple(self._sessions.values())
        for job in jobs:
            self._cancel_requested.emit(job)
        for dialog in tuple(self._dialogs.values()):
            if _alive(dialog):
                dialog.hide()
        for session in sessions:
            session.closing = True
            if _alive(session.dialog):
                session.dialog.hide()
            if _alive(session.browser):
                session.browser.close_connection()
        self._stop.set()
        for channel in channels:
            self._request_channel_stop(channel)
        self._expiry_timer.start()
        self._expire()
        for request_id in tuple(self._dialogs):
            self._retire_dialog(request_id)
        return self.close_outcome in ("closed", "closed_with_retained_stage")

__all__ = ["CollectionConnectionManager"]
