"""Embedded Sniff Studio page: live web browser + stream/MSE sniffer radar."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .widgets import StatusBadge, StudioCard, StudioPageHeader


class SniffStudioPage(QWidget):
    """Wraps MediaCaptureDialog into the single-window Studio workspace using real create_media_spec."""

    submitted = Signal()
    route_platform_url = Signal(str)
    browser_download_taken = Signal(object)
    scrape_web_requested = Signal(str)

    def __init__(self, host_obj, parent: QWidget | None = None):
        super().__init__(parent)
        self._host = host_obj
        self._embedded = None
        self._built = False
        self._proxy = None
        self._proxy_dirty = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 18, 24, 16)
        lay.setSpacing(12)

        self.status_badge = StatusBadge("尚未启动", "muted", self)
        self.status_badge.hide()
        self.bridge_badge = StatusBadge("浏览器扩展待连接", "muted", self)
        self.queue_fallback_btn = QPushButton("直接下载", self)
        self.queue_fallback_btn.setProperty("chrome", "tool")
        self.queue_fallback_btn.setProperty("tier", "ghost")
        self.queue_fallback_btn.setFixedHeight(28)
        self.queue_fallback_btn.setCursor(Qt.PointingHandCursor)
        self.queue_fallback_btn.setToolTip("将当前链接加入下载")
        self.queue_fallback_btn.clicked.connect(self._send_to_queue_fallback)
        self.page_header = StudioPageHeader(
            "网页嗅探",
            badge=self.status_badge,
            parent=self,
        )
        self.page_header.add_action(self.bridge_badge)
        self.scrape_page_btn = QPushButton("提取网页分享…", self)
        self.scrape_page_btn.setProperty("tier", "subtle")
        self.scrape_page_btn.setFixedHeight(28)
        self.scrape_page_btn.setCursor(Qt.PointingHandCursor)
        self.scrape_page_btn.setToolTip("提取当前页网盘、磁力及密码")
        self.scrape_page_btn.clicked.connect(self._scrape_current_page)
        self.page_header.add_action(self.scrape_page_btn)
        self.page_header.add_action(self.queue_fallback_btn)
        lay.addWidget(self.page_header)

        # Floating netdisk access-code helper bar (shown only when opened with an access code)
        self._active_pwd = ""
        self.pwd_bar = StudioCard(self, padding=(12, 8, 12, 8), spacing=0)
        p_row = QHBoxLayout()
        p_row.setSpacing(8)
        self.pwd_bar_lbl = QLabel("", self.pwd_bar)
        pwd_font = QFont(self.pwd_bar_lbl.font())
        pwd_font.setWeight(QFont.Weight.DemiBold)
        self.pwd_bar_lbl.setFont(pwd_font)
        p_row.addWidget(self.pwd_bar_lbl, 1)
        self.pwd_copy_btn = QPushButton("复制提取码", self.pwd_bar)
        self.pwd_copy_btn.setProperty("tier", "primary")
        self.pwd_copy_btn.clicked.connect(self._copy_active_pwd)
        p_row.addWidget(self.pwd_copy_btn)
        pwd_close_btn = QPushButton("收起", self.pwd_bar)
        pwd_close_btn.setProperty("tier", "ghost")
        pwd_close_btn.clicked.connect(self.pwd_bar.hide)
        p_row.addWidget(pwd_close_btn)
        self.pwd_bar.body_layout().addLayout(p_row)
        self.pwd_bar.hide()
        lay.addWidget(self.pwd_bar)

        self._container = StudioCard(self, padding=(4, 4, 4, 4), spacing=0)
        self._container_lay = self._container.body_layout()
        self._placeholder = QLabel("浏览器尚未打开", self._container)
        self._placeholder.setAlignment(Qt.AlignCenter)
        self._placeholder.setProperty("role", "muted")
        self._container_lay.addWidget(self._placeholder, 1)
        lay.addWidget(self._container, 1)

    def set_bridge_status(self, port: int, *, active: bool = True) -> None:
        if int(port or 0) > 0 and active:
            self.bridge_badge.set_badge(f"扩展端口 {port}", "ok")
        else:
            self.bridge_badge.set_badge("扩展未连接", "warn")

    def _scrape_current_page(self) -> None:
        dlg = self._embedded
        edit = (getattr(dlg, "url_edit", None) or getattr(dlg, "url_input", None)) if dlg is not None else None
        raw = str(edit.text() if edit is not None else "").strip()
        if not raw:
            self._host.toast_requested.emit("打开网页后可提取分享链接")
            return
        self.scrape_web_requested.emit(raw)

    def _send_to_queue_fallback(self) -> None:
        dlg = self._embedded
        edit = (getattr(dlg, "url_edit", None) or getattr(dlg, "url_input", None)) if dlg is not None else None
        raw = str(edit.text() if edit is not None else "").strip()
        if not raw:
            self._host.toast_requested.emit("输入网址后可直接下载")
            return
        added, dup, errs = self._host.admit_text(raw)
        if added:
            self._host.toast_requested.emit("已加入下载")
            self.submitted.emit()
        elif dup:
            self._host.toast_requested.emit("该链接已在队列中")
        elif errs:
            self._host.toast_requested.emit(errs[0])

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._built:
            self.ensure_initialized()
        elif self._proxy_dirty:
            self.refresh_proxy()

    def ensure_initialized(self) -> None:
        if self._built:
            return
        self._built = True
        self._proxy_dirty = False
        try:
            from ..media_capture_dialog import MediaCapturePanel

            self._proxy = self._host.s.proxy_for("sites")
            panel = MediaCapturePanel(
                self, initial_url="", proxy=self._proxy, embedded_in_sniff=True
            )
            panel.download_requested.connect(self._on_download_requested)
            panel.platform_requested.connect(self.route_platform_url.emit)
            if hasattr(panel, "browser_download_requested"):
                panel.browser_download_requested.connect(self._on_browser_download_takeover)
            self._placeholder.hide()
            self._container_lay.addWidget(panel, 1)
            panel.show()
            self._embedded = panel
            self.status_badge.set_badge("浏览器已打开", "ok")
            self.status_badge.show()
        except Exception as exc:
            self._placeholder.setText(f"浏览器启动失败：{exc}。可尝试直接下载。")
            self._placeholder.show()
            self.status_badge.set_badge("不可用", "warn")
            self.status_badge.show()

    def _copy_active_pwd(self) -> None:
        if not self._active_pwd:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self._active_pwd)
        self._host.toast_requested.emit(f"已复制提取码：{self._active_pwd}")

    def open_url(self, url: str, password: str = "") -> None:
        """Open a webpage in the embedded browser so the user can trigger free download takeover."""
        pwd = (password or "").strip()
        self._active_pwd = pwd
        if pwd:
            self.pwd_bar_lbl.setText(f"提取码：{pwd}。点击网页的普通下载按钮可转入传输。")
            self.pwd_bar.show()
        else:
            self.pwd_bar.hide()
        self.ensure_initialized()
        dlg = self._embedded
        target = str(url or "").strip()
        if dlg is None or not target:
            return
        try:
            edit = getattr(dlg, "url_edit", None) or getattr(dlg, "url_input", None)
            if edit is not None:
                edit.setText(target)
            if getattr(dlg, "_browser_supported", False) and hasattr(dlg, "open_in_browser"):
                dlg.open_in_browser()
            else:
                if hasattr(dlg, "browser_toggle") and dlg.browser_toggle.isEnabled():
                    dlg.browser_toggle.setChecked(True)
                for meth in ("open_in_browser", "_start_analysis", "start_analysis"):
                    fn = getattr(dlg, meth, None)
                    if callable(fn):
                        fn()
                        break
        except Exception as exc:
            self._host.toast_requested.emit(f"打开网页失败：{exc}。可尝试直接下载。")

    def _on_browser_download_takeover(self, payload: dict) -> None:
        """Intercept a browser-triggered free download and hand it to COZONE's transfer queue."""
        if not isinstance(payload, dict):
            return
        url = str(payload.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            return
        from ...core.media_admission import create_media_spec
        from ...core.media_discovery import MediaCandidate
        from ...core.models import TaskOptions
        from ...core.takeover_store import save_takeover_secrets

        fname = str(payload.get("filename") or "").strip()
        mime = str(payload.get("mime") or "").strip()
        referer = str(payload.get("referer") or "").strip()
        cookie = str(payload.get("cookie") or "").strip()
        ua = str(payload.get("user_agent") or "").strip()
        total_b = int(payload.get("total_bytes") or 0) or None
        takeover_headers: dict[str, str] = {}
        secret_headers: dict[str, str] = {}
        if referer:
            takeover_headers["Referer"] = referer
        if cookie:
            takeover_headers["Cookie"] = cookie
            secret_headers["Cookie"] = cookie
        if ua:
            takeover_headers["User-Agent"] = ua
        takeover_token = save_takeover_secrets(secret_headers) if secret_headers else ""
        cand = MediaCandidate(
            url=url,
            kind="document" if not mime.startswith(("video/", "audio/", "image/")) else mime.split("/", 1)[0],
            mime=mime,
            title=fname or "浏览器接管下载",
            size_bytes=total_b,
            source_url=referer,
            evidence=("browser-download-takeover",),
        )
        opts = TaskOptions(
            images=True,
            videos=True,
            audios=True,
            documents=True,
            captions=False,
            chunks=4,
            max_height=0,
            max_file_mb=self._host.s.file_size_cap(),
            min_free_mb=int(self._host.s.reserve_gb() * 1024),
        )
        eff_proxy = self._host.s.proxy_for("sites") if self._proxy is None else self._proxy
        try:
            spec = create_media_spec(cand, self._host.s.out_dir, selected=True, options=opts, proxy=eff_proxy)
            spec.options.media = dict(spec.options.media or {})
            bt_payload: dict[str, object] = {
                "url": url,
                "filename": fname,
                "headers": takeover_headers,
                "total_bytes": total_b or 0,
                "auto_categorize": True,
            }
            if takeover_token:
                bt_payload["takeover_token"] = takeover_token
            spec.options.media["browser_takeover"] = bt_payload
            res = self._host.sched.admit(spec, intent_id="studio:takeover")
            self.browser_download_taken.emit(payload)
            if res.created:
                self._host._tasks_dirty = True
                self._host.tasks_updated.emit()
                ck_hint = "，已使用当前登录会话" if cookie else ""
                self._host.toast_requested.emit(f"已加入下载：{fname or url[:48]}{ck_hint}")
                self.submitted.emit()
            else:
                self._host.toast_requested.emit(f"该下载已在队列中：{fname or url[:48]}")
        except Exception as exc:
            self._host.toast_requested.emit(f"接管下载失败：{exc}。可尝试直接下载。")

    def refresh_proxy(self) -> None:
        """Rebuild embedded sniff session when sites proxy settings change and session is idle."""
        new_proxy = self._host.s.proxy_for("sites")
        if not self._built or self._embedded is None:
            self._proxy = new_proxy
            self._proxy_dirty = False
            return
        if new_proxy == self._proxy and not self._proxy_dirty:
            return
        busy = bool(getattr(self._embedded, "busy", False) or getattr(self._embedded, "_busy", False))
        browser = getattr(self._embedded, "_browser", None)
        recording = bool(getattr(browser, "recording", False)) if browser is not None else False
        if busy or recording:
            self._proxy_dirty = True
            self._host.toast_requested.emit("当前分析或录制结束后切换代理")
            return
        self.shutdown()
        self._built = False
        self._proxy_dirty = False
        self.ensure_initialized()

    def _on_download_requested(self, candidates) -> None:
        from ...core.media_admission import create_media_spec
        from ...core.media_discovery import MediaCandidate
        from ...core.models import TaskOptions

        items = [c for c in (candidates or ()) if isinstance(c, MediaCandidate)]
        if not items:
            return
        opts = TaskOptions(
            images=bool(self._host.s.images),
            videos=bool(self._host.s.videos),
            audios=bool(self._host.s.audios),
            documents=bool(self._host.s.documents),
            captions=bool(self._host.s.captions),
            max_height=self._host.s.max_height_for("sites"),
            max_file_mb=self._host.s.file_size_cap(),
            min_free_mb=int(self._host.s.reserve_gb() * 1024),
        )
        added, dup = 0, 0
        errs: list[str] = []
        for c in items:
            try:
                spec = create_media_spec(c, self._host.s.out_dir, selected=True, options=opts, proxy=self._proxy)
                res = self._host.sched.admit(spec, intent_id="studio:sniff")
                if res.created:
                    added += 1
                else:
                    dup += 1
            except Exception as exc:
                errs.append(str(exc))
                continue
        if added:
            self._host._tasks_dirty = True
            self._host.tasks_updated.emit()
            self._host.toast_requested.emit(f"已加入下载：{added} 个媒体流" + (f"（{dup} 个重复）" if dup else ""))
            self.submitted.emit()
        elif dup:
            self._host.toast_requested.emit("所选嗅探资源已在队列中")
        elif errs:
            self._host.toast_requested.emit(f"嗅探提交失败：{errs[0]}")

    def shutdown(self) -> None:
        dlg = self._embedded
        self._embedded = None
        if dlg is not None:
            for name in ("close_capture", "_shutdown", "shutdown"):
                fn = getattr(dlg, name, None)
                if callable(fn):
                    try:
                        fn()
                        break
                    except Exception:
                        pass
            try:
                self._container_lay.removeWidget(dlg)
                dlg.hide()
                dlg.setParent(None)
                dlg.deleteLater()
            except Exception:
                pass
            self._placeholder.show()
            self.status_badge.set_badge("尚未启动", "muted")
            self.status_badge.hide()
