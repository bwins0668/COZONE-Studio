"""Explicit media discovery entry points and main-window queue admission.

The dialog owns discovery and selection. Only this GUI-thread adapter admits an
explicit selection to the ordinary scheduler; the resource workspace is separate.
"""
from __future__ import annotations

from dataclasses import asdict
import json
import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from . import icons, theme


class MediaWorkbenchMixin:
    def _build_media_workbench(self, parent):
        panel = QFrame(parent)
        panel.setObjectName("mediaWorkbench")
        panel.setFrameShape(QFrame.StyledPanel)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        title = QLabel("网页里的视频", panel)
        title.setObjectName("sectionTitle")
        title.setAccessibleName("媒体发现")
        layout.addWidget(title)
        detail = QLabel("两步：先打开页面并播放，再勾选要保存的内容。"
                        "页面里看不到地址时，再点「录制播放」。不会自动下载。", panel)
        detail.setObjectName("caption")
        detail.setWordWrap(True)
        layout.addWidget(detail)
        types = QLabel("视频  ·  音频  ·  图片  ·  字幕  ·  文档  ·  HLS / DASH", panel)
        types.setObjectName("mediaTypes")
        types.setWordWrap(True)
        layout.addWidget(types)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.media_capture_btn = QPushButton("打开嗅探…", panel)
        self.media_capture_btn.setObjectName("mediaCaptureButton")
        self.media_capture_btn.setToolTip("播放后勾选保存，不自动下载")
        icons.icon_button(self.media_capture_btn, "search")
        theme.set_tier(self.media_capture_btn, "secondary")
        self.media_capture_btn.clicked.connect(self._open_media_capture)
        self.media_capabilities_btn = QPushButton("查看支持范围…", panel)
        self.media_capabilities_btn.setObjectName("mediaCapabilitiesButton")
        self.media_capabilities_btn.setToolTip("查看平台与内容支持情况")
        self.media_capabilities_btn.clicked.connect(self._open_media_capabilities)
        actions.addWidget(self.media_capture_btn)
        actions.addWidget(self.media_capabilities_btn)
        actions.addStretch(1)
        layout.addLayout(actions)
        note = QLabel("公开预览与完整内容的范围取决于平台；需要登录、受保护或未解析的资源会明确标示。", panel)
        note.setObjectName("caption")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.media_workbench = panel
        return panel

    def _media_initial_url(self):
        from ..core.router import extract_urls

        return next((url for url in extract_urls(self.input.toPlainText())
                     if url.lower().startswith(("https://", "http://"))), "")

    def _open_media_capture(self, _checked=False):
        from .media_capture_dialog import MediaCaptureDialog

        if getattr(self, "_quitting", False) or getattr(self, "_exit_saved", False):
            return None
        proxy = self.s.proxy_for("sites")
        dialog = getattr(self, "_media_capture_dialog", None)
        if dialog is not None and not getattr(dialog, "closed", False):
            if getattr(self, "_media_capture_proxy", None) == proxy:
                dialog.show()
                dialog.raise_()
                dialog.activateWindow()
                return dialog
            # A discovery session has one frozen network context. Do not retain
            # results being fetched through a previous application proxy choice.
            dialog.close()
            if (getattr(self, "_quitting", False) or getattr(self, "_exit_saved", False)
                    or self.s.proxy_for("sites") != proxy):
                return None
        serial = getattr(self, "_media_capture_serial", 0) + 1
        self._media_capture_serial = serial
        dialog = MediaCaptureDialog(self, initial_url=self._media_initial_url(), proxy=proxy)
        dialog.setAttribute(Qt.WA_DeleteOnClose, True)
        self._media_capture_dialog = dialog
        self._media_capture_proxy = proxy
        dialog.download_requested.connect(
            lambda candidates: self._admit_media_selection(dialog, serial, candidates))
        dialog.platform_requested.connect(lambda url: self._route_media_platform(dialog, serial, url))
        dialog.finished.connect(lambda *_: self._retire_media_capture(dialog, serial))
        dialog.destroyed.connect(lambda *_: self._retire_media_capture(dialog, serial))
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        return dialog

    def _retire_media_capture(self, dialog, serial):
        if (getattr(self, "_media_capture_dialog", None) is dialog
                and getattr(self, "_media_capture_serial", 0) == serial):
            self._media_capture_dialog = None
            self._media_capture_proxy = None
            self._media_capture_serial = serial + 1

    def _media_capture_current(self, dialog, serial, generation):
        return bool(
            getattr(self, "_media_capture_dialog", None) is dialog
            and getattr(self, "_media_capture_serial", 0) == serial
            and not getattr(self, "_quitting", False)
            and not getattr(self, "_exit_saved", False)
            and not getattr(self.sched, "_stop", False)
            and not getattr(dialog, "closed", False)
            and getattr(dialog, "generation", 0) == generation
            and self.s.proxy_for("sites") == getattr(self, "_media_capture_proxy", None)
        )

    def _media_input_preferences(self):
        return dict(images=self.cb_img.isChecked(), videos=self.cb_vid.isChecked(),
                    audios=self.cb_audio.isChecked(), documents=self.cb_documents.isChecked(),
                    incremental=self.cb_incr.isChecked(), captions=self.cb_captions.isChecked(),
                    default_max_items=self.max_items.value())

    def _media_selection_context(self, options=None):
        if options is None:
            options = self._task_options("sites", self.s.stop_on_existing if self.cb_incr.isChecked() else 0)
        # The complete value includes cooldown, size and all future TaskOptions
        # fields rather than maintaining a second, incomplete list of options.
        option_token = json.dumps(asdict(options), sort_keys=True, separators=(",", ":"))
        return (str(self.s.out_dir), option_token, tuple(sorted(self._media_input_preferences().items())),
                self.s.proxy_for("sites"))

    def _admit_media_selection(self, dialog, serial, candidates):
        from ..core.errors import EngineError
        from ..core.media_admission import create_media_spec
        from ..core.media_discovery import MediaCandidate

        generation = getattr(dialog, "generation", 0)
        if not self._media_capture_current(dialog, serial, generation):
            return ()
        if not isinstance(candidates, (tuple, list)) or not 0 < len(candidates) <= 512:
            return ()
        if not all(isinstance(candidate, MediaCandidate) for candidate in candidates):
            self.notify("媒体选择无效，请重新选择要保存的资源。", level="warn")
            return ()
        options = self._task_options("sites", self.s.stop_on_existing if self.cb_incr.isChecked() else 0)
        context = self._media_selection_context(options)
        preferences = self._media_input_preferences()
        observations, seen = [], set()
        for candidate in candidates:
            if candidate.key in seen:
                continue
            seen.add(candidate.key)
            if (not self._media_capture_current(dialog, serial, generation)
                    or self._media_selection_context() != context):
                observations.append(dict(key=candidate.key, status="stale", task_id=""))
                break
            try:
                spec = create_media_spec(candidate, self.s.out_dir, selected=True, options=options,
                                         proxy=self._media_capture_proxy)
                if (not self._media_capture_current(dialog, serial, generation)
                        or self._media_selection_context() != context):
                    observations.append(dict(key=candidate.key, status="stale", task_id=""))
                    break
                result = self.sched.admit(spec, intent_id=f"media:{serial}:{generation}")
                observations.append(dict(key=candidate.key, status="added" if result.created else "already_queued",
                                         task_id=result.task_id))
            except (EngineError, ValueError, TypeError, RuntimeError, OSError):
                # Discovery URLs may contain short-lived credentials. Keep this
                # notice free of raw backend exceptions or URLs.
                observations.append(dict(key=candidate.key, status="refused", task_id=""))
        self._media_last_admission = tuple(observations)
        added = sum(item["status"] == "added" for item in observations)
        duplicate = sum(item["status"] == "already_queued" for item in observations)
        refused = sum(item["status"] in ("refused", "stale") for item in observations)
        parts = []
        if added:
            parts.append(f"已添加 {added} 个媒体任务")
        if duplicate:
            parts.append(f"{duplicate} 个链接已在队列")
        if refused:
            parts.append(f"{refused} 项未添加：选项、资源条件或本次选择已改变")
        if parts:
            self.notify("；".join(parts), level="info" if added or duplicate else "warn", timeout_ms=12000)
        if (added and self._media_capture_current(dialog, serial, generation)
                and self._media_selection_context() == context):
            for field, value in preferences.items():
                setattr(self.s, field, value)
            self._save_input_choices()
            if (self._media_capture_current(dialog, serial, generation)
                    and self._media_selection_context() == context):
                self._tell_paused_platforms({"sites": added})
        return tuple(observations)

    def _route_media_platform(self, dialog, serial, url):
        """Hand a confirmed canonical embed back to the existing capture editor."""
        generation = getattr(dialog, "generation", 0)
        if not self._media_capture_current(dialog, serial, generation):
            return False
        if not isinstance(url, str) or not re.fullmatch(r"https://v\.qq\.com/x/page/[A-Za-z0-9]{11}\.html", url):
            self.notify("平台解析地址无效，请重新分析页面中的资源。", level="warn")
            return False
        context = self._media_selection_context()
        self.set_workspace("capture")
        if (not self._media_capture_current(dialog, serial, generation)
                or self._media_selection_context() != context):
            return False
        from ..core.router import extract_urls

        already_present = url in extract_urls(self.input.toPlainText())
        added = self._place_at_end(url, builtin_only=False)
        if not added and not already_present:
            self.notify("输入框暂时无法接收该链接，请保留原内容后重试。", level="warn")
            return False
        if (self._media_capture_current(dialog, serial, generation)
                and self._media_selection_context() == context):
            dialog.close()
            self.set_workspace("capture", focus=True)
            v3_edit = getattr(getattr(self, "_v3_capture", None), "edit", None) if getattr(self, "_v3_enabled", False) else None
            (v3_edit or self.input).setFocus(Qt.OtherFocusReason)
            self.notify("平台视频链接已放入抓取输入框；核对选项后点击开始下载。", timeout_ms=10000)
        return True

    def _open_media_capabilities(self, _checked=False):
        from .media_capabilities_dialog import MediaCapabilitiesDialog

        if getattr(self, "_quitting", False) or getattr(self, "_exit_saved", False):
            return None
        dialog = getattr(self, "_media_capabilities_dialog", None)
        if dialog is None:
            dialog = MediaCapabilitiesDialog(self)
            dialog.setAttribute(Qt.WA_DeleteOnClose, True)
            self._media_capabilities_dialog = dialog

            def retire(*_args):
                if getattr(self, "_media_capabilities_dialog", None) is dialog:
                    self._media_capabilities_dialog = None

            dialog.finished.connect(retire)
            dialog.destroyed.connect(retire)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        return dialog

    def _shutdown_media_capture(self):
        dialog = getattr(self, "_media_capture_dialog", None)
        self._media_capture_serial = getattr(self, "_media_capture_serial", 0) + 1
        self._media_capture_dialog = None
        self._media_capture_proxy = None
        if dialog is not None:
            dialog.close()
        capabilities = getattr(self, "_media_capabilities_dialog", None)
        self._media_capabilities_dialog = None
        if capabilities is not None:
            capabilities.close()

    def _shutdown_motion(self):
        failures = []
        stop = getattr(self, "_stop_task_animation", None)
        if callable(stop):
            try:
                stop()
            except (RuntimeError, TypeError):
                failures.append("任务动画")
        for name in ("frame_clock", "motion_policy"):
            resource = getattr(self, name, None)
            if resource is not None:
                try:
                    resource.close()
                except (RuntimeError, TypeError):
                    failures.append(name)
        if failures:
            raise RuntimeError("界面动效退出未完整确认：" + "、".join(failures))
