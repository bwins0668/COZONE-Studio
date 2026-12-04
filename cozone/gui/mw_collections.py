"""Owned music/book pages and explicit, single-use ordinary queue admission.

Providers and pages never own a second scheduler. Confirmation authorizes exact
immutable selections in one network/output context; it is not a reusable key.
"""
from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field
import hashlib
import json
import re
from typing import Any

import shiboken6
from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QDialog, QMessageBox

_KINDS = frozenset(("music", "ebooks"))
_LABELS = {"music": "音乐", "ebooks": "电子书"}
_MAX_SELECTION = 256
_MAX_SELECTION_BYTES = 2 * 1024 * 1024
_NOTE_URL = re.compile(r'''https?://[^\s<>"']+''', re.IGNORECASE)
_NOTE_SECRET = re.compile(r"(?i)\b(access[_-]token|refresh[_-]token|token|(?:x[-_])?api[_-]?key|secret|"
                          r"signature|sign|proxy-authorization|authorization|set-cookie|cookie|session(?:id)?)"
                          r"\s*[:=].*")


def _alive(value) -> bool:
    try:
        return value is not None and shiboken6.isValid(value)
    except (RuntimeError, TypeError):
        return False


def _generation(value) -> int | None:
    try:
        number = value.generation
    except (AttributeError, RuntimeError, ReferenceError):
        return None
    return number if type(number) is int and number >= 0 else None


def _fingerprint(item, option) -> str:
    # This value stays in RAM. Redacting first would make distinct signed URLs
    # compare equal and would turn a previous approval into a different request.
    return json.dumps((item.to_dict(), option.to_dict()), ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"), allow_nan=False)


def _line(value, limit=160) -> str:
    return " ".join(str(value or "").split())[:limit]


def _safe_note(value):
    from ..core.media_discovery import redact_url

    text = _line(value[:400], 400)
    text = _NOTE_URL.sub(lambda match: redact_url(match.group(0)), text)
    # A header may contain spaces or several cookie fields. Hide the entire
    # remaining note rather than exposing the bearer value or a second field.
    return _NOTE_SECRET.sub(lambda match: match.group(1) + "=[已隐藏]", text)


def enable_all_sources(sources):
    """Search every usable source: the simple pages have no per-source switches.

    Built-in sources are switched on (and restored if an older build marked them
    deleted); a ready custom source is switched on unless it was deleted. The
    stored file is not rewritten. Z-Library is included by the user's explicit
    request; its site identity remains unverified and login-gated downloads
    still require the user's own source connection.
    """
    result = []
    for row in copy.deepcopy(list(sources)):
        if isinstance(row, dict) and row.get("status") == "ready":
            if row.get("builtin"):
                row.update(enabled=True, deleted=False)
            elif not row.get("deleted"):
                row["enabled"] = True
        result.append(row)
    return tuple(result)


@dataclass
class _Approval:
    fingerprint: str
    item: Any
    option: Any
    options: Any
    context: tuple
    out_dir: str
    proxy: str | None
    lossless_only: bool
    serial: int


@dataclass
class _CollectionPage:
    kind: str
    widget: Any
    controller: Any
    proxy: str | None
    serial: int
    ready: bool = True
    confirming: bool = False
    admitting: bool = False
    approval_serial: int = 0
    permits: dict[str, _Approval] = field(default_factory=dict)


@dataclass
class _ConnectionRequest:
    entry: _CollectionPage
    context: tuple
    manager: Any
    request_id: int
    preset_id: str


class CollectionsMixin:
    @staticmethod
    def _collection_connection_presets(kind):
        from ..core.collection_connection import connection_presets

        return connection_presets(kind)

    def _connection_manager_obj(self):
        manager = getattr(self, "_collection_connection_manager", None)
        if manager is None:
            from .collection_connection_dialog import CollectionConnectionManager

            manager = CollectionConnectionManager(parent=self)
            manager.owner_guard_factory = self.sched.capture_connection_owner_guard
            manager.selection_ready.connect(self._connection_selection_ready)
            manager.notice.connect(lambda message: self._connection_notice(manager, message))
            self._collection_connection_manager = manager
        return manager

    def _connection_notice(self, manager, message):
        if (manager is getattr(self, "_collection_connection_manager", None)
                and type(message) is str and message.strip()):
            self._connection_notify(_safe_note(message))

    def _connection_notify(self, message, *, level="info"):
        if _alive(self) and not getattr(self, "_collections_closed", False):
            self.notify(message, level=level, timeout_ms=12000)

    def _connection_worker_environment(self, spec):
        # Scheduler calls this only for a valid connection intent. Never create
        # a browser/profile from its worker thread, or give public tasks a pipe.
        manager = getattr(self, "_collection_connection_manager", None)
        if manager is None or getattr(self, "_collections_closed", False):
            raise RuntimeError("来源连接已关闭，请重新连接并选择文件。")
        return manager.worker_environment(spec)

    def _cancel_collection_connection_request(self):
        request = getattr(self, "_collection_connection_request", None)
        self._collection_connection_request = None
        timer = getattr(self, "_collection_connection_timer", None)
        if _alive(timer):
            timer.stop()
        if request is not None:
            try:
                request.manager.cancel_request(request.request_id)
            except Exception:
                return False
        return True

    def _connection_request_current(self, request):
        try:
            return bool(_alive(self) and request is not None
                        and request is getattr(self, "_collection_connection_request", None)
                        and request.manager is getattr(self, "_collection_connection_manager", None)
                        and self._collection_context(request.entry) == request.context)
        except (ValueError, TypeError, RuntimeError, ReferenceError, OverflowError):
            return False

    def _check_collection_connection_request(self):
        request = getattr(self, "_collection_connection_request", None)
        if request is not None and not self._connection_request_current(request):
            self._cancel_collection_connection_request()

    def _open_collection_connection(self, kind, preset_id=""):
        entry = getattr(self, "_collection_pages", {}).get(kind)
        if (kind not in _KINDS or type(preset_id) is not str or not self._collection_current(entry)
                or entry.confirming or entry.admitting or getattr(self, "_connection_processing", False)
                or getattr(self, "_collection_source_dialog", None) is not None):
            return False
        presets = self._collection_connection_presets(kind)
        if preset_id and preset_id not in {preset.id for preset in presets}:
            self.notify("请选择应用预置的连接来源。", level="warn")
            return False
        if self.s.proxy_for("sites") is not None:
            self.notify("账号来源使用独立浏览器的系统网络；当前应用代理无法精确应用，请先明确切换为直连。",
                        level="warn", timeout_ms=12000)
            return False
        if self.s.speed_limit_kb:
            self.notify("账号来源暂不支持精确限速；请先关闭应用限速，再重新连接。", level="warn", timeout_ms=12000)
            return False
        self._clear_collection_permits()
        self._cancel_collection_connection_request()
        context = self._collection_context(entry)
        if context is None:
            return False
        try:
            manager = self._connection_manager_obj()
            request_id = manager.open_source(kind=kind, provider_id=preset_id,
                                             lossless_only=bool(context[-1]) if kind == "music" else False)
            if type(request_id) is not int or request_id < 0:
                raise ValueError("Invalid connection request")
            request = _ConnectionRequest(entry, context, manager, request_id, preset_id)
            self._collection_connection_request = request
            if not self._connection_request_current(request):
                self._cancel_collection_connection_request()
                return False
            timer = getattr(self, "_collection_connection_timer", None)
            if timer is None:
                timer = self._collection_connection_timer = QTimer(self, interval=250)
                timer.timeout.connect(self._check_collection_connection_request)
            timer.start()
            return True
        except (ValueError, TypeError, RuntimeError, OSError):
            self._cancel_collection_connection_request()
            self.notify("来源连接未能打开，请重试。", level="warn")
            return False

    def _connection_selection_ready(self, selection):
        from ..core.collection_connection import ConnectionSelection

        request = getattr(self, "_collection_connection_request", None)
        manager = getattr(self, "_collection_connection_manager", None)
        if manager is None or getattr(self, "_connection_processing", False):
            return None
        spec = None
        committed = False
        observation = None
        owns_request = False
        try:
            if (not isinstance(selection, ConnectionSelection)
                    or not self._connection_request_current(request)
                    or getattr(self, "_collection_source_dialog", None) is not None
                    or selection.request_id != request.request_id or selection.kind != request.entry.kind
                    or not manager.is_selection_current(selection)):
                return None
            owns_request = True
            entry = request.entry
            if entry.confirming or entry.admitting:
                return None
            presets = self._collection_connection_presets(entry.kind)
            allowed = {preset.provider_id for preset in presets
                       if not request.preset_id or preset.id == request.preset_id}
            if selection.provider_id not in allowed:
                return None
            if (entry.kind == "music" and request.context[-1]
                    and (selection.lossless_only is not True or selection.quality is None
                         or selection.quality.lossless is not True)):
                self._connection_notify("当前仅下载无损，请在来源中选择可核验的无损文件。", level="warn")
                return None
            options = self._collection_options(entry.kind)
            fingerprint = json.dumps(selection.to_dict(), sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False)
            if len(fingerprint.encode("utf-8")) > _MAX_SELECTION_BYTES:
                return None
            preview = manager.preview_spec(selection, str(self.s.out_dir), options=options, ffmpeg=None,
                                           proxy=entry.proxy)
            expected = json.dumps(preview.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False)
            if not self._connection_request_current(request):
                return None
            self._connection_processing = entry.confirming = True
            try:
                accepted = self._ask_connection_downloads(selection, preview)
            finally:
                entry.confirming = False
            if (accepted is not True or not self._connection_request_current(request)
                    or not manager.is_selection_current(selection)
                    or fingerprint != json.dumps(selection.to_dict(), sort_keys=True, ensure_ascii=False,
                                                  separators=(",", ":"), allow_nan=False)):
                return None
            spec = manager.create_spec(selection, preview.out_dir, selected=True, options=copy.deepcopy(options),
                                       ffmpeg=None, proxy=entry.proxy)
            if (expected != json.dumps(spec.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False)
                    or not self._connection_request_current(request) or not manager.is_selection_current(selection)):
                return None
            entry.admitting = True
            try:
                result = self.sched.admit(spec, intent_id=f"connection:{entry.serial}:{request.request_id}")
                committed = result.created
                observation = dict(kind=entry.kind, provider_id=selection.provider_id,
                                   status="added" if result.created else "already_queued", task_id=result.task_id)
            except Exception:  # A notification may fail after Scheduler has committed the exact new task.
                with self.sched._lock:
                    state = self.sched.tasks.get(spec.id)
                    committed = state is not None and state.spec is spec
                if committed:
                    observation = dict(kind=entry.kind, provider_id=selection.provider_id,
                                       status="added_notification_error", task_id=spec.id)
                else:
                    raise
            finally:
                entry.admitting = False
            if committed:
                tasks = getattr(self, "_collection_connection_tasks", None)
                if tasks is None:
                    tasks = self._collection_connection_tasks = {}
                tasks[spec.id] = spec
            try:
                manager.admission_result(spec, committed)
            except Exception:
                if not committed:
                    raise
                # The admitted owner remains tracked even if this UI-side
                # acknowledgement fails; its worker may already be running.
                observation["status"] = "added_notification_error"
            if committed:
                state = self.sched.tasks.get(spec.id)
                if state is not None:
                    self._connection_task_changed(state)
            self._connection_last_admission = observation
            if observation["status"] == "already_queued":
                message = "已有任务，沿用该任务原有设置、连接和保存位置。"
            elif observation["status"] == "added_notification_error":
                message = "授权文件任务已加入；界面通知未完整更新，请查看下载列表。"
            else:
                message = "已加入所选授权文件下载；使用本次独立来源会话。"
            self._connection_notify(message)
            return observation
        except Exception:
            # Do not show exception text: transports/brokers can contain leases
            # or authentication details that must never enter a status/log.
            self._connection_notify("所选来源连接或保存条件已失效，请重新连接并选择文件。", level="warn")
            return None
        finally:
            if owns_request:
                self._connection_processing = False
            try:
                if spec is not None and not committed:
                    manager.revoke(spec)
                if isinstance(selection, ConnectionSelection):
                    manager.discard_selection(selection)
            except Exception:
                self._connection_notify("来源连接的回收尚未确认，请关闭连接窗口后重试。", level="warn")
            if owns_request and request is getattr(self, "_collection_connection_request", None):
                self._cancel_collection_connection_request()

    def _ask_connection_downloads(self, selection, preview):
        from ..core.audio_quality import quality_text

        manager = self._collection_connection_manager
        target = manager.output_path(preview)
        quality = quality_text(selection.quality) if selection.quality is not None else "以实际文件格式为准"
        preset = next((preset for preset in self._collection_connection_presets(selection.kind)
                       if preset.provider_id == selection.provider_id), None)
        source_name = preset.name if preset is not None else "独立来源会话"
        box = QMessageBox(self)
        box.setWindowTitle(f"确认{_LABELS[selection.kind]}授权文件下载")
        box.setTextFormat(Qt.PlainText)
        box.setText(f"将所选文件加入下载队列？\n{_line(selection.title)}\n保存位置：{target}")
        box.setInformativeText(f"{_line(source_name)} · {_line(selection.format).upper()} · {quality}\n"
                               "独立来源会话；使用系统网络；暂不支持精确限速。")
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        return box.exec() == QMessageBox.Yes

    def _connection_task_changed(self, state):
        from ..core.scheduler import CANCELED, DONE, FAILED, NEED_LOGIN, NEED_VERIFY, PAUSED

        tasks = getattr(self, "_collection_connection_tasks", {})
        spec = tasks.get(getattr(state, "id", None))
        if spec is None or state.spec is not spec:
            return
        if (self.sched.tasks.get(state.id) is not state
                or state.status in (CANCELED, DONE, FAILED, NEED_LOGIN, NEED_VERIFY, PAUSED)):
            tasks.pop(state.id, None)
            manager = getattr(self, "_collection_connection_manager", None)
            if manager is not None:
                try:
                    manager.revoke(spec)
                except Exception:
                    self._connection_notify("来源连接的回收尚未确认，请关闭连接窗口后重试。", level="warn")

    def _collection_store_obj(self):
        store = getattr(self, "_collection_store", None)
        if store is None:
            from ..core.aggregation_sources import SourceStore
            from ..core.settings import app_dir

            store = SourceStore(app_dir())
            self._collection_store = store
        return store

    def _collection_inventory(self):
        try:
            return enable_all_sources(self._collection_store_obj().load())
        except (ValueError, TypeError, OSError, RuntimeError):
            self.notify("来源配置暂不可读，当前使用内置来源；原文件未改写。", level="warn")
            return None

    def _create_collection_widget(self, kind, parent):
        if kind not in _KINDS:
            raise ValueError("Unknown collection workspace")
        if getattr(self, "_collections_closed", False):
            raise RuntimeError("集合工作区正在关闭")
        from ..core.aggregation_sources import SourceRegistry
        from .aggregation_controller import AggregationController

        if kind == "music":
            from .music_workspace import MusicWorkspace

            widget_class = MusicWorkspace
        else:
            from .ebook_workspace import EbookWorkspace

            widget_class = EbookWorkspace
        inventory = self._collection_inventory()
        if kind == "ebooks" and inventory is not None:
            # Shuge stopped publishing direct PDFs (now points at cloud-drive
            # posts); keep the stored row but do not construct a dead source.
            inventory = tuple(row for row in inventory if row.get("id") != "shuge")
        registry = SourceRegistry(kind, sources=inventory)
        proxy = self.s.proxy_for("sites")
        try:
            controller = AggregationController(kind, registry=registry, proxy=proxy, parent=parent,
                                               timeout=45 if kind == "music" else 25)
        except TypeError as error:
            if "timeout" not in str(error):
                raise
            # Injected controller doubles in older tests use the v0.30 signature.
            controller = AggregationController(kind, registry=registry, proxy=proxy, parent=parent)
        serial = getattr(self, "_collection_page_serial", 0) + 1
        self._collection_page_serial = serial
        holder = {}

        def confirm(selection):
            entry = holder.get("entry")
            return bool(entry is not None and self._confirm_collection_downloads(entry.widget, serial, selection))

        try:
            widget = widget_class(parent, controller=controller, confirm_downloads=confirm,
                                  connection_presets=self._collection_connection_presets(kind))
        except Exception:
            controller.close()
            controller.deleteLater()
            raise
        entry = _CollectionPage(kind, widget, controller, proxy, serial)
        holder["entry"] = entry
        pages = getattr(self, "_collection_pages", None)
        if pages is None:
            pages = self._collection_pages = {}
        pages[kind] = entry
        controller.setParent(widget)
        setattr(self, "music_workspace" if kind == "music" else "ebook_workspace", widget)
        widget.download_requested.connect(
            lambda selection: self._admit_collection_selection(widget, serial, selection))
        if kind == "ebooks" and hasattr(widget, "zlib_account_requested"):
            # Older/injected workspace doubles predate the account channel.
            widget.zlib_account_requested.connect(lambda: self._open_zlib_login(widget))
        widget.manage_sources_requested.connect(lambda: self._open_collection_sources(kind))
        widget.connect_source_requested.connect(lambda preset_id: self._open_collection_connection(kind, preset_id))
        widget.status_message.connect(
            lambda message: self._collection_status(widget, serial, message))
        widget.destroyed.connect(lambda *_: self._retire_collection(widget, serial))
        return widget

    def _collection_entry(self, widget, serial):
        for entry in getattr(self, "_collection_pages", {}).values():
            if entry.widget is widget and entry.serial == serial:
                return entry
        return None

    def _collection_current(self, entry) -> bool:
        try:
            return bool(
                entry is not None and entry.ready
                and getattr(self, "_collection_pages", {}).get(entry.kind) is entry
                and not getattr(self, "_collections_closed", False)
                and not getattr(self, "_quitting", False)
                and not getattr(self, "_exit_saved", False)
                and not getattr(self.sched, "_stop", False)
                and _alive(entry.widget) and _alive(entry.controller)
                and entry.widget.closed is False
                and entry.widget.controller is entry.controller
                and _generation(entry.widget) is not None
                and _generation(entry.controller) is not None
                and self.s.proxy_for("sites") == entry.proxy
            )
        except (AttributeError, RuntimeError, ReferenceError, TypeError):
            return False

    def _collection_options(self, kind):
        # These independent modules do not inherit the capture editor's date,
        # content switches, captions or number-of-posts controls.
        options = self._options("sites", 0, False, False, max_items=1, captions=False)
        options.audios = kind == "music"
        options.documents = kind == "ebooks"
        options.date_from = options.date_to = None
        options.max_height = 0
        options.min_free_mb = int(self.s.reserve_gb() * 1024)
        options.media = {}
        return options

    def _collection_context(self, entry, options=None):
        if not self._collection_current(entry):
            return None
        if options is None:
            options = self._collection_options(entry.kind)
        if entry.kind == "music":
            lossless = getattr(entry.widget, "lossless_only", None)
            if type(lossless) is not bool:
                return None
        else:
            lossless = False
        return (entry.serial, _generation(entry.widget), id(entry.controller), _generation(entry.controller),
                getattr(self, "_collection_sources_revision", 0),
                getattr(self, "_collection_settings_revision", 0), str(self.s.out_dir),
                json.dumps(asdict(options), sort_keys=True, separators=(",", ":"), allow_nan=False),
                self.s.proxy_for("sites"), self._collection_confirmation_notes(entry), lossless)

    @staticmethod
    def _collection_confirmation_notes(entry):
        notes = getattr(entry.widget, "confirmation_notes", ()) if entry is not None else ()
        if type(notes) not in (tuple, list):
            return ()
        # Keep the bounded original value in the RAM-only confirmation context,
        # so even a changed signed URL that renders redacted invalidates consent.
        return tuple(note[:400] for note in notes[:5] if type(note) is str and note.strip())

    def _clear_collection_permits(self):
        for entry in getattr(self, "_collection_pages", {}).values():
            entry.permits.clear()

    def _confirm_collection_downloads(self, widget, serial, selection):
        from ..core.aggregation_models import CatalogItem, DownloadOption
        from ..core.collection_admission import create_collection_spec
        from ..core.errors import EngineError

        entry = self._collection_entry(widget, serial)
        if (not self._collection_current(entry) or entry.confirming or entry.admitting
                or getattr(self, "_collection_source_dialog", None) is not None):
            return False
        self._clear_collection_permits()
        if not isinstance(selection, (tuple, list)) or not 0 < len(selection) <= _MAX_SELECTION:
            return False
        options = self._collection_options(entry.kind)
        context = self._collection_context(entry, options)
        if context is None:
            return False
        prepared, approvals, seen = [], {}, set()
        total_bytes = 0
        try:
            for pair in selection:
                if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                    raise ValueError("Invalid collection pair")
                item, option = pair
                if not isinstance(item, CatalogItem) or not isinstance(option, DownloadOption):
                    raise ValueError("Invalid collection DTO")
                if item.kind != entry.kind:
                    raise ValueError("Different collection kind")
                fingerprint = _fingerprint(item, option)
                total_bytes += len(fingerprint.encode("utf-8"))
                if total_bytes > _MAX_SELECTION_BYTES:
                    raise ValueError("Collection batch metadata limit")
                token = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()
                if token in seen:
                    continue
                seen.add(token)
                lossless = bool(context[-1] or (entry.kind == "music" and option.quality is not None
                                               and option.quality.lossless is True))
                spec = create_collection_spec(item, option, str(self.s.out_dir), selected=True,
                                              lossless_only=lossless, options=options, proxy=entry.proxy)
                prepared.append(spec)
                approvals[token] = _Approval(fingerprint, item, option, copy.deepcopy(options), context,
                                             str(self.s.out_dir), entry.proxy, lossless, 0)
                if self._collection_context(entry) != context:
                    return False
        except (EngineError, ValueError, TypeError, RuntimeError, OSError, OverflowError):
            self.notify("所选内容或保存条件无效，请重新选择可下载的完整资源。", level="warn")
            return False
        if not prepared:
            return False
        entry.confirming = True
        try:
            # The simple pages treat the row's own “下载” click as the confirmation.
            accepted = (True if getattr(entry.widget, "auto_confirm", False) is True
                        else self._ask_collection_downloads(entry.kind, tuple(prepared)))
        except (ValueError, TypeError, RuntimeError, OSError):
            accepted = False
        finally:
            entry.confirming = False
        if accepted is not True or self._collection_context(entry) != context:
            return False
        entry.approval_serial += 1
        for approval in approvals.values():
            approval.serial = entry.approval_serial
        entry.permits = approvals
        self._collection_last_admission = ()
        nonce = entry.approval_serial
        # Pages emit the accepted batch synchronously. A single positive-delay
        # expiration prevents a queued old signal from becoming reusable consent.
        QTimer.singleShot(1, self, lambda: self._finish_collection_batch(entry, nonce))
        return True

    def _ask_collection_downloads(self, kind, specs):
        from ..core.audio_quality import AudioQuality, quality_text
        from ..core.media_admission import candidate_from_spec
        from ..engines.media_direct import prepare_output

        lines, preview = [], []
        for spec in specs:
            data = spec.options.media.get("collection", {})
            candidate = candidate_from_spec(spec)
            target = prepare_output(spec, candidate, create=False)
            quality = data.get("quality")
            description = quality_text(AudioQuality.from_dict(quality)) if quality else "以实际文件格式为准"
            lines.append(f"{_line(candidate.title)}\n{_line(data.get('provider_id'))} · {description}\n{target}")
            preview.append(f"{_line(candidate.title, 80)} · {_line(data.get('provider_id'))} · {description}")
        entry = getattr(self, "_collection_pages", {}).get(kind)
        notes = tuple(_safe_note(note) for note in self._collection_confirmation_notes(entry))
        informative = "\n".join(preview[:3])
        if notes:
            informative += "\n\n本次未提交的项目：\n" + "\n".join(_line(note, 140) for note in notes[:2])
        if len(preview) > 3 or len(notes) > 2:
            informative += "\n更多项目与原因请展开详细信息查看。"
        detailed = "\n\n".join(lines)
        if notes:
            detailed += "\n\n本次未提交的项目：\n" + "\n".join(notes)
        box = QMessageBox(self)
        box.setWindowTitle(f"确认{_LABELS[kind]}下载")
        box.setTextFormat(Qt.PlainText)
        box.setText(f"将 {len(specs)} 项{_LABELS[kind]}加入下载队列？\n保存目录：{specs[0].out_dir}")
        box.setInformativeText(informative)
        box.setDetailedText(detailed)
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        return box.exec() == QMessageBox.Yes

    def _admit_collection_selection(self, widget, serial, pair):
        from ..core.aggregation_models import CatalogItem, DownloadOption
        from ..core.collection_admission import create_collection_spec
        from ..core.errors import EngineError

        entry = self._collection_entry(widget, serial)
        if not self._collection_current(entry) or entry.admitting:
            if entry is not None:
                entry.permits.clear()
            return None
        if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                or not isinstance(pair[0], CatalogItem) or not isinstance(pair[1], DownloadOption)):
            entry.permits.clear()
            return None
        item, option = pair
        try:
            fingerprint = _fingerprint(item, option)
            token = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()
        except (ValueError, TypeError, RuntimeError, OverflowError):
            entry.permits.clear()
            return None
        # Consume before either pure preparation or scheduler callbacks can
        # reenter this method; failed admission never restores the permission.
        approval = entry.permits.pop(token, None)
        if (approval is None or approval.fingerprint != fingerprint
                or approval.serial != entry.approval_serial
                or self._collection_context(entry) != approval.context):
            entry.permits.clear()
            return None
        entry.admitting = True
        observation = dict(kind=entry.kind, item_key=item.key, option_key=option.key,
                           approval=approval.serial, status="refused", task_id="")
        try:
            spec = create_collection_spec(approval.item, approval.option, approval.out_dir, selected=True,
                                          lossless_only=approval.lossless_only,
                                          options=approval.options, proxy=approval.proxy)
            if self._collection_context(entry) != approval.context:
                observation["status"] = "stale"
                entry.permits.clear()
            else:
                result = self.sched.admit(spec, intent_id=f"collection:{entry.serial}:{approval.serial}")
                observation.update(status="added" if result.created else "already_queued", task_id=result.task_id)
                if self._collection_context(entry) != approval.context:
                    entry.permits.clear()
        except (EngineError, ValueError, TypeError, RuntimeError, OSError, OverflowError):
            entry.permits.clear()
        finally:
            entry.admitting = False
        history = getattr(self, "_collection_last_admission", ())
        self._collection_last_admission = (*history[-255:], observation)
        return observation

    def _finish_collection_batch(self, entry, nonce):
        if entry.approval_serial != nonce:
            return
        entry.permits.clear()
        if not self._collection_current(entry):
            return
        rows = [row for row in getattr(self, "_collection_last_admission", ())
                if row["kind"] == entry.kind and row["approval"] == nonce]
        if not rows:
            return
        added = sum(row["status"] == "added" for row in rows)
        present = sum(row["status"] == "already_queued" for row in rows)
        refused = len(rows) - added - present
        parts = []
        if added:
            parts.append(f"已加入 {added} 项{_LABELS[entry.kind]}下载")
        if present:
            parts.append(f"{present} 项已有任务，沿用该任务原有设置和保存位置")
        if refused:
            parts.append(f"{refused} 项未加入，请检查内容或保存条件")
        self.notify("；".join(parts), level="info" if added or present else "warn", timeout_ms=12000)

    def _collection_status(self, widget, serial, message):
        entry = self._collection_entry(widget, serial)
        if self._collection_current(entry) and isinstance(message, str) and message.strip():
            # Providers own only metadata. Avoid accidentally publishing signed
            # addresses received through an arbitrary page status callback.
            text = _line(message, 600)
            if "http://" in text or "https://" in text:
                text = "来源状态已更新，请查看工作区中的具体条件。"
            self.statusBar().showMessage(text, 10000)

    def _retire_collection(self, widget, serial):
        entry = self._collection_entry(widget, serial)
        if entry is not None:
            request = getattr(self, "_collection_connection_request", None)
            if request is not None and request.entry is entry:
                self._cancel_collection_connection_request()
            entry.permits.clear()
            entry.ready = False
            getattr(self, "_collection_pages", {}).pop(entry.kind, None)
            if _alive(entry.controller):
                entry.controller.close()

    def _open_zlib_login(self, widget=None):
        from .zlib_login_dialog import ZlibLoginDialog

        if getattr(self, "_collections_closed", False) or getattr(self, "_quitting", False):
            return False
        dialog = ZlibLoginDialog(self, proxy=self.s.proxy_for("sites"))
        dialog.changed.connect(lambda: self._zlib_account_changed(widget))
        try:
            dialog.exec()
        finally:
            dialog.shutdown()
            dialog.deleteLater()
        self._zlib_account_changed(widget)
        return True

    def _zlib_account_changed(self, widget):
        if _alive(widget):
            if hasattr(widget, "refresh_account_button"):
                widget.refresh_account_button()
            widget.reset_context()
        self._refresh_collection_contexts(reload_sources=True)

    def _open_collection_sources(self, kind):
        from .aggregation_sources_dialog import AggregationSourcesDialog

        if kind not in _KINDS or getattr(self, "_collections_closed", False) or getattr(self, "_quitting", False):
            return False
        current = getattr(self, "_collection_source_dialog", None)
        if current is not None:
            if _alive(current):
                current.raise_()
                current.activateWindow()
            return False
        self._clear_collection_permits()
        self._cancel_collection_connection_request()
        proxy = self.s.proxy_for("sites")
        common = dict(kind=kind, store=self._collection_store_obj(), proxy=proxy,
                      connection_presets=self._collection_connection_presets(kind))
        try:
            dialog = AggregationSourcesDialog(self, restrict_music_to_qing=(kind == "music"), **common)
        except TypeError as error:
            # Older/injected dialog doubles predate the music-only filter; the
            # production dialog and current tests use the keyword.
            if "restrict_music_to_qing" not in str(error):
                raise
            dialog = AggregationSourcesDialog(self, **common)
        connection_requests = []
        dialog.connect_source_requested.connect(lambda preset_id: connection_requests.append(preset_id))
        zlib_login_requests = []
        if hasattr(dialog, "zlib_login_requested"):
            dialog.zlib_login_requested.connect(lambda: zlib_login_requests.append(True))
        self._collection_source_dialog = dialog
        try:
            accepted = dialog.exec() == QDialog.Accepted
        finally:
            if getattr(self, "_collection_source_dialog", None) is dialog:
                self._collection_source_dialog = None
            dialog.shutdown()
            dialog.close()
            dialog.deleteLater()
        if connection_requests:
            preset_id = connection_requests[-1]
            QTimer.singleShot(0, self, lambda: self._open_collection_connection(kind, preset_id))
        if zlib_login_requests:
            QTimer.singleShot(0, self, lambda: self._open_zlib_login(getattr(self, "ebook_workspace", None)))
        if (not accepted or getattr(self, "_collections_closed", False)
                or getattr(self, "_quitting", False) or getattr(self, "_exit_saved", False)):
            return False
        self._collection_sources_revision = getattr(self, "_collection_sources_revision", 0) + 1
        self._refresh_collection_contexts(reload_sources=True)
        return True

    def _refresh_collection_contexts(self, *, reload_sources=False):
        pages = tuple(getattr(self, "_collection_pages", {}).values())
        self._clear_collection_permits()
        self._cancel_collection_connection_request()
        if not pages or getattr(self, "_collections_closed", False):
            return
        from ..core.aggregation_sources import SourceRegistry

        proxy = self.s.proxy_for("sites")
        sources = self._collection_inventory() if reload_sources else None
        for entry in pages:
            if not _alive(entry.widget) or not _alive(entry.controller):
                continue
            if not reload_sources and proxy == entry.proxy:
                continue
            try:
                registry = SourceRegistry(entry.kind, sources=sources) if reload_sources else entry.controller.registry
                entry.controller.update_context(registry=registry, proxy=proxy)
                entry.proxy = proxy
                entry.widget.reset_context()
            except (ValueError, TypeError, RuntimeError, OSError):
                entry.ready = False
                entry.controller.close()
                self.notify(f"{_LABELS[entry.kind]}来源上下文未能更新，请重启后重试。", level="warn")

    def _input_settings_committed(self, reason="settings_changed"):
        # Extend the existing input hook cooperatively; the capture flow still
        # receives the same notification and is never replaced by this module.
        self._collection_settings_revision = getattr(self, "_collection_settings_revision", 0) + 1
        self._refresh_collection_contexts()
        return super()._input_settings_committed(reason)

    def _shutdown_collections(self):
        self._collections_closed = True
        self._clear_collection_permits()
        request_closed = self._cancel_collection_connection_request()
        dialog = getattr(self, "_collection_source_dialog", None)
        self._collection_source_dialog = None
        failures = [] if request_closed else ["授权请求尚在回收"]
        manager = getattr(self, "_collection_connection_manager", None)
        if manager is not None:
            try:
                if manager.close() is not True:
                    failures.append("授权连接尚在回收")
            except Exception:
                failures.append("授权连接尚在回收")
        if _alive(dialog):
            try:
                dialog.shutdown()
                dialog.reject()
            except (RuntimeError, TypeError):
                failures.append("来源配置")
        for entry in tuple(getattr(self, "_collection_pages", {}).values()):
            entry.ready = False
            try:
                if _alive(entry.widget):
                    entry.widget.close_workspace()
                if _alive(entry.controller):
                    entry.controller.close()
            except (RuntimeError, TypeError):
                failures.append(_LABELS[entry.kind])
        if failures:
            raise RuntimeError("集合工作区关闭未完整确认：" + "、".join(failures))
