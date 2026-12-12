"""Studio Top OmniBar, live IntentPopover, and quick status capsules."""
from __future__ import annotations

import sys
import weakref

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPointF, QRect, QRectF, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QImage, QKeySequence, QLinearGradient, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ... import __version__
from ...core import platforms as PF
from ...core.bt_policy import bt_enabled
from ...core.platform_groups import ALL_NETDISK_SET, LOGIN_PROMPT_NETDISK_KEYS
from ...core.path_preview import describe_path
from ...core.search_history_store import shared_search_history_store, should_record_query
from ...engines.netdisk import text_pwd
from ..task_model import fmt_bytes
from .motion import animate_property, attach_console_hover, motion_enabled, spring_curve
from .search_history_bar import SearchHistoryBar
from .theme import format_shortcut_display, mono_font, studio_theme
from .widgets import PlatformAvatar, StatusBadge, attach_elevation

_MUSIC_DOMAIN_MARKERS: tuple[str, ...] = (
    "hires.cnhifi.net",
    "cnhires.com",
    "cnhires",
    "cnhifi",
    "y.qq.com",
    "music.163.com",
    "kugou.com",
    "kuwo.cn",
    "music.apple.com",
    "open.spotify.com",
    "ximalaya.com",
    "xiaoyuzhoufm.com",
)
_MUSIC_AUDIO_MARKERS: tuple[str, ...] = (
    "podcast",
    ".flac",
    ".mp3",
    ".wav",
    ".dsf",
    ".ape",
)


def _friendly_platform_label(plat: str) -> str:
    p = str(plat or "").strip()
    if PF.is_known(p):
        return PF.label(p)
    if p in ("", "unknown", "sites"):
        return "网页链接"
    return p


def _platform_has_login(settings_obj, plat: str) -> bool:
    if settings_obj is None or not plat:
        return False
    try:
        if bool(settings_obj.cookie_spec(plat)):
            return True
    except Exception:
        pass
    try:
        from ...core import cookies as _cookies

        if plat in _cookies.TOKEN_LOGIN:
            choice = settings_obj.cookie_choice(plat)
            return getattr(choice, "mode", "auto") != "none" and _cookies.has_token_login(plat)
    except Exception:
        pass
    return False


def is_music_url(text: str) -> bool:
    low = str(text or "").strip().lower()
    if not low:
        return False
    return any(m in low for m in _MUSIC_DOMAIN_MARKERS) or any(m in low for m in _MUSIC_AUDIO_MARKERS)


def _is_music_route_target(text: str, cands) -> bool:
    low = str(text or "").strip().lower()
    if not low or not is_music_url(low):
        return False
    if any(getattr(c, "platform", "") in ALL_NETDISK_SET or getattr(c, "platform", "") == "bt" for c in (cands or ())):
        return False
    has_url = low.startswith(("http://", "https://")) or "http://" in low or "https://" in low
    has_music_domain = any(m in low for m in _MUSIC_DOMAIN_MARKERS)
    return has_url or has_music_domain


class IntentPopover(QFrame):
    """Floating smart link analysis card anchored below the OmniBar input."""

    submit_requested = Signal(str, str)  # raw_text, access_code
    login_requested = Signal(str)        # platform_key
    discover_requested = Signal(str)     # keyword
    netdisk_discover_requested = Signal(str)  # keyword -> Discover Hub Netdisk tab
    discover_all_requested = Signal(str) # keyword -> Federated 4-tab search
    scrape_web_requested = Signal(str)   # webpage URL -> batch scrape netdisk/magnet shares
    music_open_requested = Signal(str)   # CNHiFi / Music URL -> open directly in Music / CNHiFi

    def __init__(self, host: QWidget, anchor: QWidget):
        super().__init__(host)
        self.setObjectName("studioPopover")
        attach_elevation(self, blur=28, y_offset=8, alpha=110)
        self._anchor = anchor
        self._raw = ""
        self._watching = False
        self._probe_gen = 0
        self._probe_worker = None
        self._probe_fn = None
        self.auto_probe = True

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(10)
        self.avatar = PlatformAvatar("unknown", "?", self, size=36)
        top.addWidget(self.avatar)

        meta = QVBoxLayout()
        meta.setSpacing(2)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self.title_lbl = QLabel("", self)
        self.title_lbl.setProperty("role", "section")
        self.kind_badge = StatusBadge("", "accent", self)
        title_row.addWidget(self.title_lbl)
        title_row.addWidget(self.kind_badge)
        title_row.addStretch(1)
        self.path_lbl = QLabel("", self)
        self.path_lbl.setProperty("role", "muted")
        self.probe_lbl = QLabel("", self)
        self.probe_lbl.setProperty("role", "muted")
        self.probe_lbl.setWordWrap(True)
        self.probe_lbl.hide()
        meta.addLayout(title_row)
        meta.addWidget(self.path_lbl)
        meta.addWidget(self.probe_lbl)
        top.addLayout(meta, 1)

        close_btn = QPushButton("收起", self)
        close_btn.setProperty("tier", "ghost")
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.clicked.connect(self.dismiss)
        top.addWidget(close_btn)
        root.addLayout(top)

        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.pwd_edit = QLineEdit(self)
        self.pwd_edit.setPlaceholderText("提取码（若有）")
        self.pwd_edit.setFixedWidth(130)
        self.pwd_edit.hide()
        bottom.addWidget(self.pwd_edit)

        self.login_hint_btn = QPushButton("", self)
        self.login_hint_btn.setProperty("tier", "ghost")
        self.login_hint_btn.setCursor(Qt.PointingHandCursor)
        self.login_hint_btn.hide()
        self._login_plat = ""
        self.login_hint_btn.clicked.connect(lambda: self.login_requested.emit(self._login_plat) if self._login_plat else None)
        bottom.addWidget(self.login_hint_btn)

        bottom.addStretch(1)
        self.discover_all_btn = QPushButton("三源齐搜", self)
        self.discover_all_btn.setProperty("tier", "ghost")
        self.discover_all_btn.setCursor(Qt.PointingHandCursor)
        self.discover_all_btn.setToolTip("同时搜索磁力、网盘和电子书")
        self.discover_all_btn.clicked.connect(self._on_discover_all_clicked)
        self.discover_all_btn.hide()
        bottom.addWidget(self.discover_all_btn)

        self.discover_btn = QPushButton("搜磁力 / 网盘 / 电子书", self)
        self.discover_btn.setProperty("tier", "secondary")
        self.discover_btn.setCursor(Qt.PointingHandCursor)
        self.discover_btn.clicked.connect(self._on_discover_clicked)
        self.discover_btn.hide()
        bottom.addWidget(self.discover_btn)

        self.discover_netdisk_btn = QPushButton("搜网盘", self)
        self.discover_netdisk_btn.setProperty("tier", "primary")
        self.discover_netdisk_btn.setCursor(Qt.PointingHandCursor)
        self.discover_netdisk_btn.clicked.connect(self._on_discover_netdisk_clicked)
        self.discover_netdisk_btn.hide()
        bottom.addWidget(self.discover_netdisk_btn)

        self.scrape_web_btn = QPushButton("提取网页分享…", self)
        self.scrape_web_btn.setProperty("tier", "secondary")
        self.scrape_web_btn.setCursor(Qt.PointingHandCursor)
        self.scrape_web_btn.setToolTip("提取网页中的网盘和磁力链接")
        self._scrape_target = ""
        self.scrape_web_btn.clicked.connect(
            lambda: (self.dismiss(), self.scrape_web_requested.emit(self._scrape_target or self._raw))
        )
        self.scrape_web_btn.hide()
        bottom.addWidget(self.scrape_web_btn)

        self.open_music_btn = QPushButton("在音乐 / CNHiFi 打开", self)
        self.open_music_btn.setProperty("tier", "primary")
        self.open_music_btn.setCursor(Qt.PointingHandCursor)
        self.open_music_btn.setToolTip("在音乐或 CNHiFi 打开")
        self.open_music_btn.clicked.connect(
            lambda: (self.dismiss(), self.music_open_requested.emit(self._raw))
        )
        self.open_music_btn.hide()
        bottom.addWidget(self.open_music_btn)

        self.submit_btn = QPushButton("加入传输队列", self)
        self.submit_btn.setProperty("tier", "primary")
        self.submit_btn.setCursor(Qt.PointingHandCursor)
        self.submit_btn.clicked.connect(self._on_submit)
        bottom.addWidget(self.submit_btn)
        root.addLayout(bottom)

        self.history_bar = SearchHistoryBar(
            self,
            label_text="最近搜源：",
            max_visible=6,
            max_chip_chars=14,
            compact=True,
        )
        self.history_bar.bind_callbacks(
            load_fn=lambda: shared_search_history_store().list_recent("omnibar", limit=6),
            on_select=self._select_history_query,
            remove_fn=self._remove_history_query,
            clear_fn=self._clear_history_queries,
        )
        root.addWidget(self.history_bar)
        self.hide()

    def _record_omnibar_raw(self) -> str:
        kw = str(self._raw or "").strip()
        if kw and should_record_query(kw):
            shared_search_history_store().record("omnibar", kw)
        return self._raw

    def _on_discover_clicked(self) -> None:
        raw = self._record_omnibar_raw()
        self.dismiss()
        self.discover_requested.emit(raw)

    def _on_discover_netdisk_clicked(self) -> None:
        raw = self._record_omnibar_raw()
        self.dismiss()
        self.netdisk_discover_requested.emit(raw)

    def _on_discover_all_clicked(self) -> None:
        raw = self._record_omnibar_raw()
        self.dismiss()
        self.discover_all_requested.emit(raw)

    def _select_history_query(self, query: str) -> None:
        kw = str(query or "").strip()
        if not kw:
            return
        if isinstance(self._anchor, QLineEdit):
            self._anchor.blockSignals(True)
            self._anchor.setText(kw)
            self._anchor.blockSignals(False)
        self._raw = kw
        if should_record_query(kw):
            shared_search_history_store().record("omnibar", kw)
        self.dismiss()
        self.discover_requested.emit(kw)

    def _remove_history_query(self, query: str) -> None:
        shared_search_history_store().remove("omnibar", query)
        self.history_bar.refresh()
        if self.isVisible():
            self.place()

    def _clear_history_queries(self) -> None:
        shared_search_history_store().clear("omnibar")
        self.history_bar.refresh()
        if self.isVisible():
            self.place()

    def show_recent_history(self) -> bool:
        self.history_bar.set_suppressed(False)
        self.history_bar.refresh()
        if not self.history_bar.chip_queries():
            return False
        self._raw = ""
        self._probe_gen += 1
        self.probe_lbl.hide()
        self.probe_lbl.clear()
        self.probe_lbl.setStyleSheet("")
        self.avatar.set_platform("unknown", "史")
        self.title_lbl.setText("最近搜索历史")
        self.kind_badge.set_badge(f"{len(self.history_bar.chip_queries())} 条记录", "muted")
        self.path_lbl.setText("点击标签重新搜索")
        self.pwd_edit.hide()
        self.login_hint_btn.hide()
        self.scrape_web_btn.hide()
        self.open_music_btn.hide()
        self.discover_netdisk_btn.hide()
        self.discover_btn.hide()
        self.discover_all_btn.hide()
        self.submit_btn.hide()
        self.history_bar.show()
        self.place()
        self.show()
        self.raise_()
        if not self._watching and QApplication.instance() is not None:
            QApplication.instance().installEventFilter(self)
            self._watching = True
        return True

    def _on_submit(self) -> None:
        raw = self._raw
        code = self.pwd_edit.text().strip() if not self.pwd_edit.isHidden() else ""
        self.dismiss()
        self.submit_requested.emit(raw, code)

    def show_analysis(self, raw: str, info: dict, host_obj) -> None:
        self._raw = raw.strip()
        self._probe_gen += 1
        if not self._raw:
            self.dismiss()
            return
        self.probe_lbl.hide()
        self.probe_lbl.clear()
        self.probe_lbl.setStyleSheet("")
        count = int(info.get("count", 0))
        plats = list(info.get("platforms") or ())
        if count == 0:
            self.avatar.set_platform("unknown", "搜")
            self.title_lbl.setText("未找到链接，可搜索关键词")
            self.kind_badge.set_badge(f"{len(ALL_NETDISK_SET)}大网盘 / 磁力 / 电子书", "muted")
            self.path_lbl.setText(f"关键词：{self._raw[:80]}")
            self.pwd_edit.hide()
            self.login_hint_btn.hide()
            self.scrape_web_btn.hide()
            self.open_music_btn.hide()
            self.discover_netdisk_btn.show()
            self.discover_btn.show()
            self.discover_all_btn.show()
            self.submit_btn.hide()
        else:
            self.discover_netdisk_btn.hide()
            self.discover_all_btn.hide()
            p0 = plats[0] if plats else "unknown"
            cands = list(info.get("candidates") or ())
            scrape_cand = next(
                (
                    c.url
                    for c in cands
                    if c.platform in ("unknown", "sites")
                    and str(c.url or "").lower().startswith(("http://", "https://"))
                ),
                "",
            )
            self._scrape_target = scrape_cand
            self.scrape_web_btn.setVisible(bool(scrape_cand))
            music_target = _is_music_route_target(self._raw, cands)
            self.open_music_btn.setVisible(music_target)
            self.submit_btn.setProperty("tier", "secondary" if music_target else "primary")
            self.submit_btn.style().unpolish(self.submit_btn)
            self.submit_btn.style().polish(self.submit_btn)
            label = _friendly_platform_label(p0)
            short = PF.short(p0) if PF.is_known(p0) else ("音" if music_target else "网")
            self.avatar.set_platform(p0, short)
            if len(plats) > 1 or count > 1:
                self.title_lbl.setText(
                    f"已识别 {count} 个链接（{' · '.join(_friendly_platform_label(p) for p in plats[:4])}）"
                )
                self.kind_badge.set_badge("批量解析就绪", "accent")
            else:
                self.title_lbl.setText(f"识别到 {label}")
                badge_txt = (
                    "音乐 / CNHiFi"
                    if music_target
                    else ("BT / 磁力" if p0 == "bt" else ("自动还原链接" if info.get("restored_count") else "链接就绪"))
                )
                self.kind_badge.set_badge(badge_txt, "ok" if p0 != "bt" or bt_enabled() else "warn")
            rule = PF.info(p0).naming if PF.is_known(p0) else ""
            desc = describe_path(str(host_obj.s.out_dir or ""), rule)
            upwds = tuple(info.get("unpack_passwords") or ())
            extra_p = f"  ·  解压码: {', '.join(upwds[:2])}" if upwds else ""
            sem_s = str(info.get("semantic_summary") or "")
            extra_sem = f"  ·  {sem_s}" if sem_s else ""
            self.path_lbl.setText(f"预计保存：{desc.platform_rule or desc.raw}{extra_p}{extra_sem}")

            if info.get("needs_netdisk_code"):
                self.pwd_edit.show()
                netdisk_cands = [c for c in cands if c.platform in ALL_NETDISK_SET]
                if len(netdisk_cands) == 1:
                    self.pwd_edit.setPlaceholderText("提取码（若有）")
                    from ...engines.netdisk import pwd_from_query
                    found_pwd = pwd_from_query(netdisk_cands[0].raw_url) or pwd_from_query(self._raw) or text_pwd(self._raw)
                    if found_pwd:
                        self.pwd_edit.setText(found_pwd)
                    else:
                        self.pwd_edit.clear()
                else:
                    self.pwd_edit.setPlaceholderText("缺码兜底提取码")
                    self.pwd_edit.clear()
                if p0 in LOGIN_PROMPT_NETDISK_KEYS:
                    has_ck = _platform_has_login(getattr(host_obj, "s", None), p0)
                    self._login_plat = p0
                    self.login_hint_btn.setText("已登录" if has_ck else f"{label} 未登录，去登录")
                    self.login_hint_btn.show()
                else:
                    self.login_hint_btn.hide()
            else:
                self.pwd_edit.hide()
                self.login_hint_btn.hide()

            self.discover_btn.hide()
            self.submit_btn.show()
            self.submit_btn.setText("BT 未开启" if p0 == "bt" and not bt_enabled() else f"加入传输队列 ({count})")
            self.submit_btn.setEnabled(not (p0 == "bt" and not bt_enabled()))

            if self.auto_probe and count == 1 and len(cands) == 1:
                from ...core import router as _rt
                from ...core.share_extract import _NETDISK_PLATFORMS
                c0 = cands[0]
                if p0 in _NETDISK_PLATFORMS or _rt.is_short_url(c0.url):
                    self._start_async_probe(self._raw, host_obj)

        self.history_bar.set_suppressed(count != 0)
        self.history_bar.refresh()
        was_visible = self.isVisible()
        self.place()
        if not was_visible and motion_enabled(self.parentWidget()):
            end_r = self.geometry()
            start_r = QRect(end_r.x(), max(46, end_r.y() - 10), end_r.width(), end_r.height())
            self.setGeometry(start_r)
            self.show()
            self.raise_()
            animate_property(self, b"geometry", start_r, end_r, duration=185, curve=spring_curve(0.65))
        else:
            self.show()
            self.raise_()
        if not self._watching and QApplication.instance() is not None:
            QApplication.instance().installEventFilter(self)
            self._watching = True

    def _start_async_probe(self, raw_text: str, host_obj) -> None:
        import os

        if self._probe_fn is None and os.environ.get("OG_INTENT_PROBE", "1") == "0":
            return
        from ...core.intent_probe import probe_input_intent
        from ..qthreads import FnWorker

        gen = self._probe_gen
        fn = self._probe_fn or probe_input_intent
        settings_obj = getattr(host_obj, "s", None)
        self.probe_lbl.setText("正在检查链接和磁盘空间…")
        self.probe_lbl.show()

        def _work(stop):
            return fn(raw_text, settings=settings_obj, stop=stop)

        prev_pw = self._probe_worker
        if prev_pw is not None:
            self._probe_worker = None
            try:
                from ..qthreads import disconnect_all, release

                prev_pw.cancel()
                disconnect_all(prev_pw.done)
                release(prev_pw)
            except Exception:
                pass
        w = FnWorker(_work)
        self._probe_worker = w
        w.done.connect(lambda res, err, g=gen, wk=w, ho=host_obj: self._on_probe_done(g, wk, res, err, ho), Qt.QueuedConnection)
        w.start()

    def _on_probe_done(self, gen: int, worker, res, err, host_obj) -> None:
        from ..qthreads import release

        if worker is self._probe_worker:
            self._probe_worker = None
        release(worker)
        if gen != self._probe_gen or err or res is None or self.isHidden():
            return
        label = _friendly_platform_label(res.platform)
        short = PF.short(res.platform) if PF.is_known(res.platform) else "网"
        self.avatar.set_platform(res.platform, short)
        self.title_lbl.setText(f"《{res.title[:34]}》" if res.title else f"识别到 {label}")
        if res.badge_text:
            self.kind_badge.set_badge(res.badge_text, res.badge_tone or "accent")
        if res.is_netdisk and self.pwd_edit.isHidden():
            self.pwd_edit.show()
            if res.access_code:
                self.pwd_edit.setText(res.access_code)
            if res.platform in LOGIN_PROMPT_NETDISK_KEYS and host_obj is not None:
                has_ck = _platform_has_login(getattr(host_obj, "s", None), res.platform)
                self._login_plat = res.platform
                self.login_hint_btn.setText("已登录" if has_ck else f"{label} 未登录，去登录")
                self.login_hint_btn.show()
        if res.detail_line:
            self.probe_lbl.setText(res.detail_line)
            if res.dead_alert:
                self.probe_lbl.setProperty("role", "err_strong")
                self.submit_btn.setText("分享已失效，仍可重试")
            elif res.quota_warning:
                self.probe_lbl.setProperty("role", "warn_strong")
            else:
                self.probe_lbl.setProperty("role", "muted")
            self.probe_lbl.style().unpolish(self.probe_lbl)
            self.probe_lbl.style().polish(self.probe_lbl)
            self.probe_lbl.show()
        self.place()

    def place(self) -> None:
        host = self.parentWidget()
        if host is None:
            return
        pos = self._anchor.mapTo(host, QPoint(0, self._anchor.height() + 6))
        w = max(460, min(680, self._anchor.width() + 60, host.width() - 32))
        self.adjustSize()
        h = max(112, self.sizeHint().height())
        x = max(16, min(pos.x(), host.width() - w - 16))
        self.setGeometry(x, pos.y(), w, h)

    def dismiss(self) -> None:
        self._probe_gen += 1
        pw = self._probe_worker
        if pw is not None:
            self._probe_worker = None
            try:
                from ..qthreads import release
                release(pw)
            except Exception:
                pass
        if self._watching and QApplication.instance() is not None:
            QApplication.instance().removeEventFilter(self)
            self._watching = False
        if motion_enabled(self) and self.isVisible():
            cur = self.geometry()
            end_r = QRect(cur.x(), max(40, cur.y() - 8), cur.width(), cur.height())
            animate_property(self, b"geometry", cur, end_r, duration=110, curve=QEasingCurve.InCubic, on_finished=self.hide)
        else:
            self.hide()

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if studio_theme.is_dark and self.width() > 36:
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)
            hi = QLinearGradient(14.0, 0.0, float(self.width()) - 14.0, 0.0)
            hi.setColorAt(0.0, QColor(255, 255, 255, 0))
            hi.setColorAt(0.5, QColor(244, 244, 246, 28))
            hi.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.setPen(QPen(hi, 1.0))
            p.drawLine(QPointF(14.0, 1.0), QPointF(float(self.width()) - 14.0, 1.0))
            p.end()

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        if ev.type() == QEvent.MouseButtonPress and self.isVisible() and isinstance(obj, QWidget):
            if not (obj is self or self.isAncestorOf(obj) or obj is self._anchor or self._anchor.isAncestorOf(obj)):
                self.dismiss()
        elif ev.type() == QEvent.KeyPress and ev.key() == Qt.Key_Escape and self.isVisible():
            self.dismiss()
            return True
        return False


class _WorkspaceItemButton(QPushButton):
    """Workspace switcher popover button with Console Gaming Platform tactile hover rim & cursor sheen."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._console_hover = attach_console_hover(self, radius=10.0)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        ch = getattr(self, "_console_hover", None)
        if ch is not None and (ch.hover_t > 0.005 or ch.pressed or ch.focused):
            p = QPainter(self)
            ch.paint(p, QRectF(self.rect()), radius=10.0)
            p.end()


class WorkspaceSwitcherPopover(QFrame):
    """Floating top-left workspace module dropdown anchored below OmniBar's brand switcher."""

    workspace_selected = Signal(str)
    visibility_changed = Signal(bool)

    _MODULES: tuple[tuple[str, str, str, str, str], ...] = (
        ("cinema", "影院", "film", "豆瓣热榜、新番和在线播放", "Ctrl+Shift+1"),
        ("live", "直播", "tv", "电视、电台和节目表", "Ctrl+Shift+2"),
        ("music", "音乐", "music", "搜索、播放和下载音乐", "Ctrl+Shift+3"),
        ("grab", "采集", "download", "链接采集、搜索和传输", "Ctrl+Shift+4"),
        ("ebook", "电子书", "book", "在线阅读、离线书架与多格式导出", "Ctrl+Shift+5"),
    )

    def __init__(self, host: QWidget, anchor: QWidget):
        super().__init__(host)
        self.setObjectName("studioWorkspacePopover")
        attach_elevation(self, blur=28, y_offset=8, alpha=110)
        self._anchor = anchor
        self._watching = False
        self._active_ws = "cinema"
        self._item_btns: dict[str, QPushButton] = {}
        self._dot_lbls: dict[str, tuple[QLabel, str]] = {}
        self._check_lbls: dict[str, QLabel] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(6)

        hdr = QLabel("切换工作区", self)
        hdr.setProperty("role", "heading")
        hdr.setContentsMargins(6, 2, 6, 2)
        root.addWidget(hdr)

        for ws_id, title, icon_key, desc, shortcut in self._MODULES:
            btn = _WorkspaceItemButton(self)
            btn.setObjectName("studioWorkspaceItem")
            btn.setCursor(Qt.PointingHandCursor)
            btn.setFixedHeight(56)
            btn.setProperty("active", ws_id == self._active_ws)
            bl = QHBoxLayout(btn)
            bl.setContentsMargins(10, 8, 10, 8)
            bl.setSpacing(10)

            dot = QLabel("", btn)
            dot.setObjectName("studioBrandDot")
            dot.setFixedSize(28, 28)
            dot.setAlignment(Qt.AlignCenter)
            dot.setStyleSheet("background: transparent; border: none;")
            dot.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            bl.addWidget(dot)
            self._dot_lbls[ws_id] = (dot, icon_key)

            txt_col = QVBoxLayout()
            txt_col.setContentsMargins(0, 0, 0, 0)
            txt_col.setSpacing(1)
            top_line = QHBoxLayout()
            top_line.setContentsMargins(0, 0, 0, 0)
            top_line.setSpacing(6)
            t_lbl = QLabel(title, btn)
            t_lbl.setProperty("role", "section")
            t_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            sc_lbl = QLabel(format_shortcut_display(shortcut), btn)
            sc_lbl.setFont(mono_font(7.8))
            sc_lbl.setProperty("role", "subtle")
            sc_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            top_line.addWidget(t_lbl)
            top_line.addStretch(1)
            top_line.addWidget(sc_lbl)

            d_lbl = QLabel(desc, btn)
            d_lbl.setProperty("role", "muted")
            d_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            txt_col.addLayout(top_line)
            txt_col.addWidget(d_lbl)
            bl.addLayout(txt_col, 1)

            chk = QLabel("", btn)
            chk.setFixedSize(16, 16)
            chk.setAlignment(Qt.AlignCenter)
            chk.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            bl.addWidget(chk)

            btn.clicked.connect(lambda _c=False, w=ws_id: self._choose(w))
            root.addWidget(btn)
            self._item_btns[ws_id] = btn
            self._check_lbls[ws_id] = chk

        self._bind_theme()
        self._refresh_checks()
        self.hide()

    def _bind_theme(self) -> None:
        ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            try:
                studio_theme.theme_changed.disconnect(_on_theme)
            except (RuntimeError, TypeError):
                pass

        def _on_theme(_name: str = "") -> None:
            w = ref()
            if w is None:
                _unbind()
                return
            try:
                _ = w.objectName()
                w._refresh_checks()
            except RuntimeError:
                _unbind()

        self._unbind_theme = _unbind
        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _choose(self, ws_id: str) -> None:
        self.dismiss()
        self.workspace_selected.emit(ws_id)

    def set_active_workspace(self, ws_id: str) -> None:
        self._active_ws = ws_id
        for k, btn in self._item_btns.items():
            btn.setProperty("active", k == ws_id)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self._refresh_checks()

    def _refresh_checks(self, *_args) -> None:
        pix = studio_theme.icon("check", "accent", 14).pixmap(14, 14)
        for k, lbl in self._check_lbls.items():
            lbl.setPixmap(pix if k == self._active_ws else QPixmap())
        for k, (dot, icon_key) in self._dot_lbls.items():
            active = k == self._active_ws
            dot.setText("")
            dot.setPixmap(studio_theme.icon(icon_key, "accent" if active else "text", 16).pixmap(16, 16))

    def place(self) -> None:
        host = self.parentWidget()
        if host is None:
            return
        pos = self._anchor.mapTo(host, QPoint(0, self._anchor.height() + 6))
        w = min(464, max(380, host.width() - 32))
        self.adjustSize()
        h = max(154, self.sizeHint().height())
        x = max(12, min(pos.x(), host.width() - w - 12))
        self.setGeometry(x, pos.y(), w, h)

    def popup(self) -> None:
        self.place()
        self.show()
        self.raise_()
        if not self._watching and QApplication.instance() is not None:
            QApplication.instance().installEventFilter(self)
            self._watching = True
        self.visibility_changed.emit(True)

    def dismiss(self) -> None:
        was_vis = self.isVisible()
        if self._watching and QApplication.instance() is not None:
            QApplication.instance().removeEventFilter(self)
            self._watching = False
        self.hide()
        if was_vis:
            self.visibility_changed.emit(False)

    def toggle(self) -> None:
        if self.isVisible():
            self.dismiss()
        else:
            self.popup()

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        if ev.type() == QEvent.MouseButtonPress and self.isVisible() and isinstance(obj, QWidget):
            if not (obj is self or self.isAncestorOf(obj) or obj is self._anchor or self._anchor.isAncestorOf(obj)):
                self.dismiss()
        elif ev.type() == QEvent.KeyPress and ev.key() == Qt.Key_Escape and self.isVisible():
            self.dismiss()
            return True
        return False


class OmniBar(QWidget):
    """Unified 56px Studio top command header."""

    toggle_rail_clicked = Signal()
    workspace_toggle_clicked = Signal()
    cinema_search_requested = Signal(str)
    live_search_requested = Signal(str)
    music_search_requested = Signal(str)
    ebook_search_requested = Signal(str)
    command_palette_clicked = Signal()
    pause_clicked = Signal()
    notifications_clicked = Signal()
    theme_toggle_clicked = Signal()
    bridge_clicked = Signal()
    mini_pill_clicked = Signal()
    help_clicked = Signal()
    win_minimize_clicked = Signal()
    win_maximize_clicked = Signal()
    win_close_clicked = Signal()

    def __init__(self, host_obj, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("studioTopBar")
        self.setFixedHeight(48)
        self._host = host_obj
        self._compact = False
        self._frameless = False
        self._maximized = False
        self._active_workspace = "cinema"
        self._bridge_port = 0
        self._nav_rail_visible = True

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 7, 10, 7)
        lay.setSpacing(6)

        # Left brand & collapse trigger
        self.rail_btn = QPushButton(self)
        self.rail_btn.setProperty("tier", "ghost")
        self.rail_btn.setFixedSize(32, 32)
        self.rail_btn.setCursor(Qt.PointingHandCursor)
        self.rail_btn.setToolTip("折叠 / 展开导航栏")
        self.rail_btn.clicked.connect(self.toggle_rail_clicked)
        lay.addWidget(self.rail_btn, 0, Qt.AlignVCenter)

        # Clickable Workspace Switcher Button (replaces static brand mark)
        self.workspace_btn = QPushButton(self)
        self.workspace_btn.setObjectName("studioWorkspaceBtn")
        self.workspace_btn.setCheckable(True)
        self.workspace_btn.setFixedHeight(34)
        self.workspace_btn.setCursor(Qt.PointingHandCursor)
        self.workspace_btn.setToolTip("切换工作区")
        self.workspace_btn.clicked.connect(self.workspace_toggle_clicked)
        ws_lay = QHBoxLayout(self.workspace_btn)
        ws_lay.setContentsMargins(4, 3, 6, 3)
        ws_lay.setSpacing(7)

        brand_dot = QLabel("", self.workspace_btn)
        brand_dot.setObjectName("studioBrandDot")
        brand_dot.setFixedSize(26, 26)
        brand_dot.setAlignment(Qt.AlignCenter)
        brand_dot.setStyleSheet("background: transparent; border: none;")
        brand_dot.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._brand_dot = brand_dot
        self._brand_logo_pix = self._load_brand_logo_pixmap()
        if not self._brand_logo_pix.isNull():
            brand_dot.setPixmap(self._brand_logo_pix)
        else:
            brand_dot.setPixmap(studio_theme.icon("film", "accent", 16).pixmap(16, 16))
        ws_lay.addWidget(brand_dot)

        title = QLabel("影院", self.workspace_btn)
        title.setObjectName("studioBrandTitle")
        title.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._brand_title = title
        ws_lay.addWidget(title)

        chev = QLabel("", self.workspace_btn)
        chev.setFixedSize(14, 14)
        chev.setAlignment(Qt.AlignCenter)
        chev.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._brand_chev = chev
        chev.hide()
        ws_lay.addWidget(chev)

        self.workspace_btn.setMinimumWidth(84)
        lay.addWidget(self.workspace_btn, 0, Qt.AlignVCenter)

        ver = QLabel(f"v{__version__}", self)
        ver.setProperty("role", "subtle")
        ver.hide()
        self._ver_lbl = ver
        lay.addWidget(ver, 0, Qt.AlignVCenter)
        lay.addSpacing(4)

        # Center Universal Spotlight OmniBar input (visible only in grab workspace to avoid double search bars)
        self.input = QLineEdit(self)
        self.input.setObjectName("studioOmniInput")
        self.input.setFixedHeight(34)
        self.input.setMaximumWidth(620)
        self.input.setAccessibleName("粘贴下载链接")
        self._search_act = self.input.addAction(studio_theme.icon("search", "subtle", 14), QLineEdit.LeadingPosition)
        self.input.returnPressed.connect(self._on_return)
        self._debounce = QTimer(self, singleShot=True, interval=180, timeout=self._emit_analyse)
        self.input.textChanged.connect(lambda _t: self._debounce.start())
        self.input.installEventFilter(self)
        self.input.hide()
        lay.addStretch(1)
        lay.addWidget(self.input, 4, Qt.AlignVCenter)

        cmd_label = format_shortcut_display("Ctrl+K") if sys.platform == "darwin" else "Ctrl K"
        self.cmd_btn = QPushButton(cmd_label, self)
        self.cmd_btn.setProperty("pill", True)
        self.cmd_btn.setFont(mono_font(8.2))
        self.cmd_btn.setFixedHeight(30)
        self.cmd_btn.setCursor(Qt.PointingHandCursor)
        self.cmd_btn.setToolTip(format_shortcut_display("命令面板（Ctrl+K）"))
        self.cmd_btn.clicked.connect(self.command_palette_clicked)
        self.cmd_btn.hide()
        lay.addWidget(self.cmd_btn, 0, Qt.AlignVCenter)
        lay.addStretch(1)

        self.bridge_btn = QPushButton("伴侣", self)
        self.bridge_btn.setProperty("pill", True)
        self.bridge_btn.setProperty("bridge", "active")
        self.bridge_btn.setFixedHeight(30)
        self.bridge_btn.setCursor(Qt.PointingHandCursor)
        self.bridge_btn.setToolTip("浏览器桥接运行中")
        self.bridge_btn.clicked.connect(self.bridge_clicked)
        self.bridge_btn.hide()
        lay.addWidget(self.bridge_btn, 0, Qt.AlignVCenter)

        # Right status & controls (uniform 30px baseline; status capsules auto-hidden when idle / 0 unread)
        self.speed_btn = QPushButton("空闲", self)
        self.speed_btn.setProperty("pill", True)
        self.speed_btn.setFont(mono_font(8.5))
        self.speed_btn.setFixedHeight(30)
        self.speed_btn.setCursor(Qt.PointingHandCursor)
        self.speed_btn.clicked.connect(self.pause_clicked)
        self.speed_btn.hide()
        lay.addWidget(self.speed_btn, 0, Qt.AlignVCenter)

        self.notify_btn = QPushButton("", self)
        self.notify_btn.setProperty("pill", True)
        self.notify_btn.setFixedHeight(30)
        self.notify_btn.setCursor(Qt.PointingHandCursor)
        self.notify_btn.setToolTip("通知与异常中心")
        self.notify_btn.clicked.connect(self.notifications_clicked)
        self.notify_btn.hide()
        lay.addWidget(self.notify_btn, 0, Qt.AlignVCenter)

        tools_lay = QHBoxLayout()
        tools_lay.setContentsMargins(0, 0, 0, 0)
        tools_lay.setSpacing(4)

        self.mini_btn = QPushButton(self)
        self.mini_btn.setProperty("tier", "ghost")
        self.mini_btn.setFixedSize(30, 30)
        self.mini_btn.setCursor(Qt.PointingHandCursor)
        self.mini_btn.setToolTip("切换下载浮条")
        self.mini_btn.clicked.connect(self.mini_pill_clicked)
        tools_lay.addWidget(self.mini_btn)

        self.help_btn = QPushButton(self)
        self.help_btn.setProperty("tier", "ghost")
        self.help_btn.setFixedSize(30, 30)
        self.help_btn.setCursor(Qt.PointingHandCursor)
        self.help_btn.setAccessibleName("问号")
        self._help_clicks = 0
        self._help_reset = QTimer(self, singleShot=True, interval=850, timeout=self._reset_help_clicks)
        self.help_btn.pressed.connect(lambda: self._set_help_icon(True))
        self.help_btn.released.connect(lambda: self._set_help_icon(False))
        self.help_btn.clicked.connect(self._count_help_click)
        tools_lay.addWidget(self.help_btn)

        self.theme_btn = QPushButton(self)
        self.theme_btn.setProperty("tier", "ghost")
        self.theme_btn.setFixedSize(30, 30)
        self.theme_btn.setCursor(Qt.PointingHandCursor)
        self.theme_btn.setToolTip("切换主题")
        self.theme_btn.clicked.connect(self.theme_toggle_clicked)
        tools_lay.addWidget(self.theme_btn)
        lay.addLayout(tools_lay)

        # Frameless integrated window controls (visible on desktop Windows frameless shell)
        self._win_ctrl_box = QWidget(self)
        win_lay = QHBoxLayout(self._win_ctrl_box)
        win_lay.setContentsMargins(4, 0, 0, 0)
        win_lay.setSpacing(2)

        self._win_sep = QFrame(self._win_ctrl_box)
        self._win_sep.setFixedSize(1, 16)
        self._win_sep.hide()
        win_lay.addWidget(self._win_sep, 0, Qt.AlignVCenter)
        win_lay.addSpacing(6)

        self.win_min_btn = QPushButton(self._win_ctrl_box)
        self.win_min_btn.setProperty("tier", "win")
        self.win_min_btn.setFixedSize(34, 30)
        self.win_min_btn.setToolTip("最小化")
        self.win_min_btn.clicked.connect(self.win_minimize_clicked)
        self.win_min_btn.hide()
        win_lay.addWidget(self.win_min_btn)

        self.win_max_btn = QPushButton(self._win_ctrl_box)
        self.win_max_btn.setProperty("tier", "win")
        self.win_max_btn.setFixedSize(34, 30)
        self.win_max_btn.setToolTip("最大化 / 还原")
        self.win_max_btn.clicked.connect(self.win_maximize_clicked)
        self.win_max_btn.hide()
        win_lay.addWidget(self.win_max_btn)

        self.win_close_btn = QPushButton(self._win_ctrl_box)
        self.win_close_btn.setProperty("tier", "win_close")
        self.win_close_btn.setFixedSize(36, 30)
        self.win_close_btn.setToolTip("关闭窗口")
        self.win_close_btn.clicked.connect(self.win_close_clicked)
        self.win_close_btn.hide()
        win_lay.addWidget(self.win_close_btn)
        self._win_ctrl_box.hide()
        lay.addWidget(self._win_ctrl_box, 0, Qt.AlignVCenter)

        self.popover: IntentPopover | None = None
        self._bind_theme()
        self._refresh_icons()

    def _bind_theme(self) -> None:
        ref = weakref.ref(self)
        bound = [True]

        def _unbind(*_args) -> None:
            if not bound[0]:
                return
            bound[0] = False
            try:
                studio_theme.theme_changed.disconnect(_on_theme)
            except (RuntimeError, TypeError):
                pass

        def _on_theme(_name: str = "") -> None:
            w = ref()
            if w is None:
                _unbind()
                return
            try:
                _ = w.objectName()
                w._refresh_icons()
            except RuntimeError:
                _unbind()

        self._unbind_theme = _unbind
        studio_theme.theme_changed.connect(_on_theme)
        try:
            self.destroyed.connect(_unbind)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def shutdown(self) -> None:
        unbind_fn = getattr(self, "_unbind_theme", None)
        if callable(unbind_fn):
            unbind_fn()
        for tmr in (getattr(self, "_debounce", None), getattr(self, "_help_reset", None)):
            if tmr is not None:
                try:
                    tmr.stop()
                except RuntimeError:
                    pass

    def set_frameless_controls(self, enabled: bool) -> None:
        self._frameless = bool(enabled) and sys.platform != "darwin"
        for w in (self._win_ctrl_box, self._win_sep, self.win_min_btn, self.win_max_btn, self.win_close_btn):
            w.setVisible(self._frameless)

    def set_maximized(self, maximized: bool) -> None:
        self._maximized = bool(maximized)
        self.win_max_btn.setIcon(studio_theme.icon("win_restore" if self._maximized else "win_max", "muted", 13))

    def set_workspace_open(self, opened: bool) -> None:
        self.workspace_btn.blockSignals(True)
        self.workspace_btn.setChecked(bool(opened))
        self.workspace_btn.blockSignals(False)
        self._refresh_workspace_chevron(bool(opened))

    @staticmethod
    def _load_brand_logo_pixmap() -> QPixmap:
        import sys
        from pathlib import Path
        base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[3]))
        for cand in (base / "assets" / "cozone.png", Path(__file__).resolve().parents[3] / "assets" / "cozone.png"):
            if cand.exists():
                px = QPixmap(str(cand))
                if not px.isNull():
                    return px.scaled(24, 24, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        return QPixmap()

    def set_workspace_mode(self, ws_id: str) -> None:
        self._active_workspace = str(ws_id or "cinema")
        has_logo = hasattr(self, "_brand_logo_pix") and not self._brand_logo_pix.isNull()
        self._brand_dot.setStyleSheet("background: transparent; border: none;")
        if self._active_workspace == "cinema":
            self._brand_dot.setText("")
            if has_logo:
                self._brand_dot.setPixmap(self._brand_logo_pix)
            else:
                self._brand_dot.setPixmap(studio_theme.icon("film", "accent", 16).pixmap(16, 16))
            self._brand_title.setText("影院")
            self.input.setAccessibleName("搜索影视或粘贴链接")
        elif self._active_workspace == "live":
            self._brand_dot.setText("")
            self._brand_dot.setPixmap(studio_theme.icon("tv", "accent", 16).pixmap(16, 16))
            self._brand_title.setText("直播")
            self.input.setAccessibleName("筛选频道或粘贴 M3U 地址")
        elif self._active_workspace == "music":
            self._brand_dot.setText("")
            self._brand_dot.setPixmap(studio_theme.icon("music", "accent", 16).pixmap(16, 16))
            self._brand_title.setText("音乐")
            self.input.setAccessibleName("搜索音乐或粘贴链接")
        elif self._active_workspace == "ebook":
            self._brand_dot.setText("")
            self._brand_dot.setPixmap(studio_theme.icon("book", "accent", 16).pixmap(16, 16))
            self._brand_title.setText("电子书")
            self.input.setAccessibleName("搜索电子书或粘贴链接")
        else:
            self._brand_dot.setText("")
            if has_logo:
                self._brand_dot.setPixmap(self._brand_logo_pix)
            else:
                self._brand_dot.setPixmap(studio_theme.icon("download", "accent", 16).pixmap(16, 16))
            self._brand_title.setText("采集")
            self.input.setAccessibleName("粘贴下载链接")
        if self._active_workspace in ("cinema", "live", "music", "ebook"):
            self.input.hide()
            if self.popover is not None and self.popover.isVisible():
                self.popover.dismiss()
        else:
            self.input.show()

    def set_nav_rail_visible(self, visible: bool) -> None:
        self._nav_rail_visible = bool(visible)
        show_chev = not self._nav_rail_visible
        if hasattr(self, "_brand_chev"):
            self._brand_chev.setVisible(show_chev)
        self.workspace_btn.setMinimumWidth(112 if show_chev else 84)
        if show_chev:
            self._refresh_workspace_chevron(self.workspace_btn.isChecked())

    def _refresh_workspace_chevron(self, opened: bool = False) -> None:
        if hasattr(self, "_brand_chev"):
            if self._nav_rail_visible:
                self._brand_chev.hide()
                return
            self._brand_chev.show()
            icon_name = "chevron_up" if opened else "chevron_down"
            self._brand_chev.setPixmap(studio_theme.icon(icon_name, "muted", 13).pixmap(13, 13))

    def is_drag_region(self, local_pos: QPoint) -> bool:
        """True when ``local_pos`` hits empty OmniBar header space or non-interactive brand labels."""
        child = self.childAt(local_pos)
        if child is not None and (child is self.workspace_btn or self.workspace_btn.isAncestorOf(child)):
            return False
        return child is None or isinstance(child, QLabel)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if self._frameless and event.button() == Qt.LeftButton:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            if self.is_drag_region(pos):
                self.win_maximize_clicked.emit()
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if self._frameless and event.button() == Qt.LeftButton:
            pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
            if self.is_drag_region(pos):
                win = self.window()
                if win is not None and win.windowHandle() is not None:
                    win.windowHandle().startSystemMove()
                    event.accept()
                    return
        super().mousePressEvent(event)

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        if (
            obj is self.input
            and ev.type() == QEvent.KeyPress
            and ev.key() == Qt.Key_Down
            and not self.input.text().strip()
            and self.popover is not None
            and self.input.isVisible()
        ):
            if self.popover.show_recent_history():
                return True
        if obj is self.input and ev.type() == QEvent.KeyPress and ev.matches(QKeySequence.Paste):
            cb = QApplication.clipboard()
            md = cb.mimeData() if cb is not None else None
            if md is not None:
                from ...core.qr_decode import decode_qr_image, extract_qr_payloads_from_files, is_image_file
                payloads: tuple[str, ...] = ()
                if md.hasUrls():
                    imgs = [u.toLocalFile() for u in md.urls() if u.isLocalFile() and is_image_file(u.toLocalFile())]
                    if imgs:
                        payloads = extract_qr_payloads_from_files(imgs)
                elif md.hasImage():
                    img = md.imageData()
                    if isinstance(img, QImage) and not img.isNull():
                        payloads = decode_qr_image(img)
                if payloads:
                    self.input.setText(" ".join(payloads))
                    self._emit_analyse()
                    return True
        return super().eventFilter(obj, ev)

    def set_compact(self, compact: bool) -> None:
        self._compact = bool(compact)
        self.cmd_btn.hide()
        self.refresh_status()

    def set_bridge_status(self, port: int) -> None:
        self._bridge_port = max(0, int(port or 0))
        if self._bridge_port > 0:
            self.bridge_btn.setToolTip(f"桥接端口 {self._bridge_port}")
        self.bridge_btn.hide()

    def attach_popover(self, host_widget: QWidget) -> IntentPopover:
        self.popover = IntentPopover(host_widget, self.input)
        return self.popover

    @staticmethod
    def _looks_like_downloadable_link(text: str) -> bool:
        low = str(text or "").strip().lower()
        if not low:
            return False
        if low.startswith("magnet:"):
            return True
        if low.startswith(("http://", "https://")):
            if any(ext in low for ext in (".m3u8", ".m3u", ".mp4", ".flv", ".ts")):
                return False
            return True
        return False

    @staticmethod
    def _is_music_link(text: str) -> bool:
        return is_music_url(text)

    def _emit_analyse(self) -> None:
        if self.popover is None:
            return
        text = self.input.text().strip()
        if not text:
            self.popover.dismiss()
            return
        if self._active_workspace == "live":
            if self._looks_like_downloadable_link(text):
                info = self._host.analyse_text(text)
                if info.get("count", 0) > 0:
                    self.popover.show_analysis(text, info, self._host)
                    return
            self.popover.dismiss()
            return
        if self._active_workspace == "music":
            if self._looks_like_downloadable_link(text):
                info = self._host.analyse_text(text)
                cands = list(info.get("candidates") or ())
                if info.get("count", 0) > 0 and not _is_music_route_target(text, cands):
                    self.popover.show_analysis(text, info, self._host)
                    return
            self.popover.dismiss()
            return
        if self._active_workspace == "ebook":
            if self._looks_like_downloadable_link(text):
                info = self._host.analyse_text(text)
                if info.get("count", 0) > 0:
                    self.popover.show_analysis(text, info, self._host)
                    return
            self.popover.dismiss()
            return
        info = self._host.analyse_text(text)
        self.popover.show_analysis(text, info, self._host)

    def _on_return(self) -> None:
        if self.popover is None:
            return
        text = self.input.text().strip()
        if not text:
            return
        if self._active_workspace == "live":
            if self._looks_like_downloadable_link(text):
                info = self._host.analyse_text(text)
                if info.get("count", 0) > 0:
                    self.popover.show_analysis(text, info, self._host)
                    return
            self.popover.dismiss()
            self.live_search_requested.emit(text)
            return
        if self._active_workspace == "music":
            if self._looks_like_downloadable_link(text):
                info = self._host.analyse_text(text)
                cands = list(info.get("candidates") or ())
                if info.get("count", 0) > 0 and not _is_music_route_target(text, cands):
                    self.popover.show_analysis(text, info, self._host)
                    return
            self.popover.dismiss()
            self.music_search_requested.emit(text)
            return
        if self._active_workspace == "ebook":
            if self._looks_like_downloadable_link(text):
                info = self._host.analyse_text(text)
                if info.get("count", 0) > 0:
                    self.popover.show_analysis(text, info, self._host)
                    return
            self.popover.dismiss()
            self.ebook_search_requested.emit(text)
            return
        info = self._host.analyse_text(text)
        cands = list(info.get("candidates") or ())
        if _is_music_route_target(text, cands):
            self.popover.dismiss()
            self.music_search_requested.emit(text)
            return
        if info["count"] > 0:
            self.popover.show_analysis(text, info, self._host)
        else:
            if should_record_query(text):
                shared_search_history_store().record("omnibar", text)
            if self._active_workspace == "cinema":
                self.popover.dismiss()
                self.cinema_search_requested.emit(text)
            else:
                self.popover.dismiss()
                self.popover.discover_requested.emit(text)

    def refresh_status(self) -> None:
        sched = self._host.sched
        paused = bool(sched.paused)
        speed = sched.total_speed()
        running = sum(1 for t in sched.tasks.values() if t.status == "running")
        queued = sum(1 for t in sched.tasks.values() if t.status == "queued")
        if paused:
            self.speed_btn.setText("已暂停" if self._compact else "队列已暂停，可继续")
            self.speed_btn.setIcon(studio_theme.icon("play", "warn", 14))
            self.speed_btn.show()
        elif speed > 0:
            self.speed_btn.setText(f"↓ {fmt_bytes(speed)}/s" if self._compact else f"↓ {fmt_bytes(speed)}/s · {running} 个进行中")
            self.speed_btn.setIcon(studio_theme.icon("pause", "ok", 14))
            self.speed_btn.show()
        elif running > 0:
            self.speed_btn.setText(f"解析中 ({running})" if self._compact else f"解析中 · {running} 个活跃")
            self.speed_btn.setIcon(studio_theme.icon("pause", "accent", 14))
            self.speed_btn.show()
        elif queued > 0:
            self.speed_btn.setText(f"排队 ({queued})" if self._compact else f"排队中 · {queued} 个等待")
            self.speed_btn.setIcon(studio_theme.icon("pause", "accent", 14))
            self.speed_btn.show()
        else:
            self.speed_btn.setText("空闲" if self._compact else "空闲")
            self.speed_btn.setIcon(studio_theme.icon("pause", "muted", 14))
            self.speed_btn.hide()

        unread = self._host.unread_notice_count()
        if unread > 0:
            self.notify_btn.setText(f" {unread}")
            self.notify_btn.setIcon(studio_theme.icon("bell", "err", 14))
            self.notify_btn.show()
        else:
            self.notify_btn.setText("")
            self.notify_btn.setIcon(studio_theme.icon("bell", "muted", 14))
            self.notify_btn.hide()

    def _set_help_icon(self, pressed: bool) -> None:
        self.help_btn.setIcon(studio_theme.icon("help", "accent" if pressed else "muted", 14))

    def _reset_help_clicks(self) -> None:
        self._help_reset.stop()
        self._help_clicks = 0

    def _count_help_click(self) -> None:
        self._help_clicks += 1
        # 第四击触发（用户口径：点击四次按钮之后弹出来），850ms 内计数
        if self._help_clicks == 4:
            self._reset_help_clicks()
            self.help_clicked.emit()
        else:
            self._help_reset.start()

    def _refresh_icons(self, *_args) -> None:
        self.rail_btn.setIcon(studio_theme.icon("sidebar", "muted", 16))
        self._refresh_workspace_chevron(self.workspace_btn.isChecked() if hasattr(self, "workspace_btn") else False)
        if hasattr(self, "_brand_dot"):
            has_logo = hasattr(self, "_brand_logo_pix") and not self._brand_logo_pix.isNull()
            if self._active_workspace in ("live", "music", "ebook") or not has_logo:
                fallback_key = {
                    "live": "tv",
                    "music": "music",
                    "ebook": "book",
                    "cinema": "film",
                }.get(self._active_workspace, "download")
                self._brand_dot.setText("")
                self._brand_dot.setPixmap(studio_theme.icon(fallback_key, "accent", 16).pixmap(16, 16))
        self.bridge_btn.setIcon(studio_theme.icon("link", "accent", 13))
        self.mini_btn.setIcon(studio_theme.icon("pin", "muted", 14))
        self._set_help_icon(self.help_btn.isDown())
        if hasattr(self, "_search_act"):
            self._search_act.setIcon(studio_theme.icon("search", "subtle", 14))
        is_dark = studio_theme.is_dark
        self.theme_btn.setIcon(studio_theme.icon("sun" if is_dark else "moon", "muted", 15))
        self.win_min_btn.setIcon(studio_theme.icon("win_min", "muted", 13))
        self.win_max_btn.setIcon(studio_theme.icon("win_restore" if self._maximized else "win_max", "muted", 13))
        self.win_close_btn.setIcon(studio_theme.icon("win_close", "muted", 13))
        self._win_sep.setObjectName("studioDialogDivider")
        self.refresh_status()
