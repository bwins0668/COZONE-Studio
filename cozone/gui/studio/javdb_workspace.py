"""JavDB cinema-grade workspace as a DB-portal section page (Wave C J1-J9, research A07)."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import replace
import inspect
from pathlib import Path
import re
import threading
import time
from urllib.parse import urlsplit
import uuid

from PySide6.QtCore import QObject, SIGNAL, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from ...core.cinema_models import CinemaItem
from ...core.db_credentials import JavdbCredentialStore
from ...core.db_diag import describe_shape, forget_secrets, log_step, register_secret
from ...core.javdb_catalog import build_catalog_url, parse_catalog_html
from ...core.javdb_models import (
    AUTH_REQUIRED_CATEGORIES,
    HOME_URL,
    JavdbCatalogResult,
    JavdbDetailResult,
    JavdbPageState,
    JavdbStreamCandidate,
    LOGIN_URL,
    SITE_HOSTS,
    extract_official_api_hosts_from_startup,
    extract_official_mirrors_from_startup,
    is_official_site_host,
    sanitize_external_javdb_url,
    state_label,
)
from ...core.javdb_session import JavdbSessionStore
from ...core.javdb_streams import build_stream_headers, merge_dynamic_stream_url, parse_detail_html
from ...core.javdb_api import (
    JavdbApiClient,
    JavdbApiError,
    detail_payload_to_detail_result,
    extract_play_candidates,
    extract_play_source_ids,
    preview_candidates_from_detail,
    records_to_catalog_result,
)
from ...core.javdb_html_client import JavdbHybridClient
from ...core.javdb_transport import JavdbTransport, JavdbTransportError
from ..qthreads import FnWorker, disconnect_all, release
from .db_detail_page import DbDetailPage
from .db_detail_sections import CoverLabel, ElidedLabel, FoldSection, ensure_wcag_fg, extract_clean_movie_code
from .db_section import DbSectionPage
from .javdb_auth_panel import JavdbAuthPanel
from .javdb_cinema_stage import JavdbCinemaStage
from .javdb_login_dialog import JavdbLoginDialog
from .javdb_player_window import JavdbPlayerWindow
from .javdb_web_bridge import JavdbWebBridge, redact_portal_text
from .theme import studio_theme
from .widgets import _bind_theme_changed, studio_confirm

_REAL_JAVDB_API_CLIENT_CLS = JavdbApiClient
_LOGIN_URL = LOGIN_URL
_HOME_URL = HOME_URL
_SITE_HOSTS = set(SITE_HOSTS)
_READY = "官方站点"
_CALM_LOGIN_PROMPT = "点击登录（支持内置网页 / Cookie）"
_CAPTCHA_LOGIN_PROMPT = "点击「登录」输入图形验证码即可登录账号"
_WEB_SESSION_LABEL = "网页会话"
_VIDEO_PATH_RE = re.compile(r"^/v/([A-Za-z0-9]+)$")
_VIDEO_ID_IN_URL_RE = re.compile(r"/v/([A-Za-z0-9]{1,64})(?=[/?#]|$)")
_ERR_CLASS_PREFIX_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception):\s*")
# 与 db_portal._JAVDB_SECTION_KEY 保持同值（避免 import 环：db_portal 惰性导入本模块）
_SECTION_KEY = "javdb"

# E 侧幕：墙与面板各自的最小宽度；两者放不下时面板直接占满
_STAGE_MIN_WIDTH = 420
_PANEL_MIN_WIDTH = 420
_PANEL_DEFAULT_WIDTH = 540
_DETAIL_CACHE_MAX = 32
_DETAIL_CACHE_TTL_S = 300.0
_CATALOG_CACHE_MAX = 24
_CATALOG_CACHE_TTL_S = 300.0
_INTERACTIVE_CATALOG_TIMEOUT_S = 2.6


def _is_site_url(url: QUrl) -> bool:
    if not (
        url.isValid()
        and url.scheme() == "https"
        and not url.userInfo()
        and url.port(443) == 443
    ):
        return False
    host = url.host().lower()
    return host in _SITE_HOSTS or is_official_site_host(host)


def _is_upgrade_required_error(err: object) -> bool:
    """Return True when an error indicates the deprecated/gated password API endpoint."""
    if err is None:
        return False
    action = str(getattr(err, "action", "") or "").strip()
    if action.lower() == "upgraderequired":
        return True
    try:
        status_code = int(getattr(err, "status_code", 0) or 0)
    except (TypeError, ValueError):
        status_code = 0
    if status_code == 426:
        return True
    text = str(getattr(err, "message", "") or err)
    lowered = text.lower()
    return (
        "upgraderequired" in lowered
        or "upgrade required" in lowered
        or "旧版密码直登" in text
        or "需官方客户端校验" in text
        or "更新 app" in lowered
    )


def _external_url(current: QUrl) -> QUrl:
    # Do not forward private URLs, query strings, or fragments to a separate browser session.
    raw = current.toString() if isinstance(current, QUrl) else str(current or "")
    return QUrl(sanitize_external_javdb_url(raw))


def _make_global_proxy_getter(parent: object) -> Callable[[], str | None]:
    def _get_proxy() -> str | None:
        if parent is None:
            return None
        try:
            settings_obj = getattr(parent, "s", None)
            if settings_obj is None:
                host_obj = getattr(parent, "host", None)
                settings_obj = getattr(host_obj, "s", None) if host_obj is not None else None
            fn = getattr(settings_obj, "effective_proxy", None)
            if callable(fn):
                val = fn()
                return str(val).strip() or None if val else None
        except Exception:
            return None
        return None

    return _get_proxy


def _normalize_candidate_url(url: str) -> str:
    raw = str(url or "").strip()
    if raw.startswith("//"):
        return f"https:{raw}"
    return raw


def _movie_id_of(item: object) -> str:
    """Movie id of a catalog item: ``vod_id`` first, then the ``/v/{id}`` part of its URL."""
    movie_id = str(getattr(item, "vod_id", "") or "").strip()
    if movie_id:
        return movie_id
    match = _VIDEO_ID_IN_URL_RE.search(str(getattr(item, "detail_url", "") or ""))
    return match.group(1) if match else ""


def _log_step(chain: str, step: str, ok: bool = True, detail: object = "") -> None:
    """Emit a strictly token-redacted step line through ``cozone.db``."""
    safe_detail = redact_portal_text(detail) if detail not in ("", None) else ""
    log_step(chain, step, ok, safe_detail)


def _clean_err(err: object) -> str:
    """User-facing text of a worker error (drops the ``JavdbApiError:`` class prefix)."""
    return redact_portal_text(_ERR_CLASS_PREFIX_RE.sub("", str(err or ""))).strip()


def _item_for_movie_id(movie_id: str) -> CinemaItem:
    return CinemaItem(
        key=f"javdb:{movie_id}",
        title=str(movie_id or ""),
        source_id="javdb",
        source_name="影库",
        vod_id=movie_id,
        detail_url=f"{_HOME_URL.rstrip('/')}/v/{movie_id}",
    )


def _safe_referer(url_text: str) -> str:
    clean = str(url_text or "").strip()
    if clean and _is_site_url(QUrl(clean)):
        return clean
    return _HOME_URL


def _fallback_item_from_url(current_url: QUrl) -> CinemaItem:
    vid = ""
    detail_url = _HOME_URL
    if isinstance(current_url, QUrl) and _is_site_url(current_url):
        match = _VIDEO_PATH_RE.fullmatch(current_url.path() or "")
        if match:
            vid = match.group(1)
            detail_url = f"{_HOME_URL.rstrip('/')}/v/{vid}"
    return CinemaItem(
        key=f"javdb:{vid}" if vid else "javdb:web",
        title=str(vid) if vid else "官方网页视频",
        source_id="javdb",
        source_name="影库",
        vod_id=vid,
        detail_url=detail_url,
    )


def _resolve_studio_host(portal: object) -> QWidget | None:
    """J2: 从 portal 反查 StudioWindow 宿主（settings ``s`` 通道；portal._studio 优先）。"""
    candidates: list[object] = [getattr(portal, "_studio", None)]
    node: object = portal
    for _ in range(8):
        parent = getattr(node, "parent", None)
        node = parent() if callable(parent) else None
        if node is None:
            break
        candidates.append(node)
    for node in candidates:
        if node is None:
            continue
        if getattr(node, "s", None) is not None or getattr(node, "host", None) is not None:
            return node
    return None


class JavdbSectionPage(DbSectionPage):
    """JavDB 板块页（v0.90 E 侧幕）：左侧海报墙常驻，右侧详情面板可拖宽、可放大成整页。

    ``panel_state`` 是唯一的面板状态：``closed`` → ``side`` → ``full``。实现
    ``db_section.DbSectionPage`` 协议；``shutdown()`` 幂等下探 ``controller.shutdown()``。
    """

    cross_section_search_requested = Signal(str)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        host: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("dbJavdbSection")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.section_key = _SECTION_KEY
        self._catalog_started = False
        self._detail_page: DbDetailPage | None = None
        self._detail_item: CinemaItem | None = None
        self._detail_history: list[CinemaItem] = []
        self._panel_state = "closed"
        self._want_full = False
        self._panel_width = _PANEL_DEFAULT_WIDTH
        self._pending_open = ""  # "first" | "last"：翻页完成后打开该页的首 / 末部
        self._unbind_theme: Callable[[], None] | None = None
        self.setFocusPolicy(Qt.StrongFocus)

        root = QVBoxLayout(self)
        self._root_layout = root
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        # J2：宿主显式注入（StudioWindow settings 通道），Dialog 壳退役
        self._controller = _JavdbWorkspaceController(self, root, host=host)

        self._splitter = self._controller.cinema_splitter
        self._detail_host = QWidget(self._splitter)
        self._detail_host.setObjectName("javdbDetailHost")
        self._detail_host.setAttribute(Qt.WA_StyledBackground, True)
        self._detail_host.setMinimumWidth(_PANEL_MIN_WIDTH)
        host_lay = QVBoxLayout(self._detail_host)
        host_lay.setContentsMargins(0, 0, 0, 0)
        self._splitter.addWidget(self._detail_host)
        self._splitter.setStretchFactor(0, 1)
        self._splitter.setStretchFactor(1, 0)
        self._splitter.splitterMoved.connect(self._on_splitter_moved)
        self._detail_host.hide()

        self._controller.cinema_stage.item_selected.connect(self._on_stage_item_selected)
        self._controller.catalog_applied.connect(self._on_catalog_applied)
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    # --------------------------------------------------------- 4-theme WCAG styling

    @staticmethod
    def _detail_contrast_override_qss() -> str:
        """WCAG AA (>= 4.5:1) overrides for detail buttons, badges, and notices across all 4 themes."""
        t = studio_theme.token
        bg = t("bg")
        card2 = t("card2")
        hover = t("hover")
        border = t("border")
        border_strong = t("border_strong")
        accent = t("accent")
        accent_bg = t("accent_bg")
        ok_bg = t("ok_bg")
        warn_bg = t("warn_bg")
        err_bg = t("err_bg")

        play_fg = ensure_wcag_fg(t("accent_fg"), accent, min_ratio=5.5)
        muted_bg = ensure_wcag_fg(t("muted"), bg, min_ratio=5.0)
        text_card2 = ensure_wcag_fg(t("text"), card2, min_ratio=5.0)
        tag_fg = ensure_wcag_fg(t("text"), accent_bg, min_ratio=5.2)
        chip_fg = ensure_wcag_fg(t("muted"), card2, min_ratio=5.2)
        sub_fg = ensure_wcag_fg(t("warn"), warn_bg, min_ratio=5.5)
        hd_fg = ensure_wcag_fg(t("ok"), ok_bg, min_ratio=5.5)
        notice_fg = ensure_wcag_fg(t("text"), card2, min_ratio=5.0)
        notice_warn_fg = ensure_wcag_fg(t("text"), warn_bg, min_ratio=5.0)
        notice_err_fg = ensure_wcag_fg(t("err"), err_bg, min_ratio=5.5)

        return (
            f"QPushButton#dbDetailPlayBtn, QPushButton#dbDetailLoginBtn {{"
            f" color: {play_fg}; background-color: {accent}; }}"
            f"QPushButton#dbDetailPreviewBtn, QPushButton#dbDetailQueueBtn,"
            f" QPushButton#dbDetailCrossSearchBtn {{"
            f" color: {text_card2}; background-color: {card2}; border: 1px solid {border}; }}"
            f"QPushButton#dbDetailPreviewBtn:hover, QPushButton#dbDetailQueueBtn:hover,"
            f" QPushButton#dbDetailCrossSearchBtn:hover {{"
            f" background-color: {hover}; border: 1px solid {border_strong}; }}"
            f"QPushButton#dbDetailWantBtn, QPushButton#dbDetailWatchedBtn {{ color: {muted_bg}; }}"
            f"QLabel#dbDetailTag {{ color: {tag_fg}; background-color: {accent_bg}; }}"
            f"QLabel#dbDetailChip {{ color: {chip_fg}; background-color: {card2}; }}"
            f"QLabel#dbDetailChipSub {{ color: {sub_fg}; background-color: {warn_bg}; }}"
            f"QLabel#dbDetailChipHd {{ color: {hd_fg}; background-color: {ok_bg}; }}"
            f"QLabel#dbDetailCacheBadge {{ color: {hd_fg}; background-color: {ok_bg}; border: 1px solid {border}; }}"
            f'QPushButton#dbDetailCopyBtn[copied="true"] {{ color: {hd_fg}; background-color: {ok_bg};'
            f" border: 1px solid {border_strong}; }}"
            f"QLabel#dbDetailChipPikpak {{ color: {play_fg}; background-color: {accent}; }}"
            f"QLabel#dbDetailNotice {{ color: {notice_fg}; background-color: {card2}; }}"
            f'QLabel#dbDetailNotice[level="warn"] {{ color: {notice_warn_fg}; background-color: {warn_bg}; }}'
            f'QLabel#dbDetailNotice[level="err"] {{ color: {notice_err_fg}; background-color: {err_bg}; }}'
        )

    def _apply_detail_page_theme(self, page: DbDetailPage) -> None:
        override = self._detail_contrast_override_qss()
        base = page.styleSheet()
        marker = "/* s19-wcag-override */"
        if marker in base:
            base = base.split(marker, 1)[0]
        page.setStyleSheet(f"{base}\n{marker}\n{override}")
        play_btn = getattr(page, "_play_btn", None)
        if play_btn is not None:
            play_fg = ensure_wcag_fg(studio_theme.token("accent_fg"), studio_theme.token("accent"))
            play_btn.setIcon(studio_theme.icon("play", size=13, color_override=play_fg))
        cross_btn = getattr(page, "_cross_search_btn", None)
        if cross_btn is not None:
            cross_fg = ensure_wcag_fg(studio_theme.token("text"), studio_theme.token("card2"))
            cross_btn.setIcon(studio_theme.icon("search", size=13, color_override=cross_fg))
        for sec in page.findChildren(FoldSection):
            sec.apply_theme()
        for elided in page.findChildren(ElidedLabel):
            elided.apply_theme()
        for cover in page.findChildren(CoverLabel):
            cover.apply_theme()
        toast = getattr(page, "_toast", None)
        if toast is not None and callable(getattr(toast, "apply_theme", None)):
            try:
                toast.apply_theme()
            except RuntimeError:
                pass

    def _hook_detail_page_theme(self, page: DbDetailPage) -> None:
        orig_apply = page._apply_qss

        def _wrapped_apply(*args) -> None:
            orig_apply(*args)
            if not self._db_section_shut:
                self._apply_detail_page_theme(page)

        page._apply_qss = _wrapped_apply  # type: ignore[method-assign]
        self._apply_detail_page_theme(page)

    def _hidpi_scale(self) -> float:
        raw_pct = int(getattr(studio_theme, "scale_pct", 100) or 100)
        ui_scale = max(100, min(150, raw_pct)) / 100.0
        try:
            dpr = float(self.devicePixelRatioF() or 1.0)
        except Exception:
            dpr = 1.0
        dpr_scale = min(1.35, 1.0 + (dpr - 1.0) * 0.4) if dpr >= 1.4 else 1.0
        return max(ui_scale, dpr_scale)

    def _apply_hidpi_spacing(self) -> None:
        """Scale workspace margins, layout spacing, and splitter handle cleanly for 100%-150% HiDPI."""
        scale = self._hidpi_scale()
        hi = scale > 1.05
        margin = 10 if not hi else min(16, int(round(10 * scale)))
        spacing = 8 if not hi else min(14, int(round(8 * scale)))
        handle = 6 if not hi else min(8, int(round(6 * scale)))
        if hasattr(self, "_root_layout") and self._root_layout is not None:
            self._root_layout.setContentsMargins(margin, margin, margin, margin)
            self._root_layout.setSpacing(spacing)
        if hasattr(self, "_splitter") and self._splitter is not None:
            self._splitter.setHandleWidth(handle)

    def apply_theme(self) -> None:
        """Apply 4-theme WCAG AA (>= 4.5:1) palette across workspace chrome, wall, and detail panel."""
        if self._db_section_shut:
            return
        self._apply_hidpi_spacing()
        t = studio_theme.token
        scale = self._hidpi_scale()
        f12 = max(11, int(round(12 * scale)))
        pad_x = 8 if scale <= 1.05 else max(8, int(round(8 * scale)))
        pad_y = 2 if scale <= 1.05 else max(3, int(round(3 * scale)))
        bg = t("bg")
        card2 = t("card2")
        divider = t("divider")
        border_strong = t("border_strong")
        text_bg = ensure_wcag_fg(t("text"), bg)
        muted_bg = ensure_wcag_fg(t("muted"), bg)
        self.setStyleSheet(
            f"QWidget#dbJavdbSection, QWidget#javdbDetailHost {{ background-color: {bg}; color: {text_bg}; }}"
            f"QSplitter#javdbBrowseSplitter::handle {{ background-color: {divider}; }}"
            f"QSplitter#javdbBrowseSplitter::handle:hover {{ background-color: {border_strong}; }}"
            f"QLabel#javdbSessionHint {{ color: {muted_bg}; background: transparent; font-size: {f12}px; }}"
            f"QLabel#javdbStatus {{ color: {muted_bg}; background: transparent; font-size: {f12}px; }}"
            f"QComboBox#javdbProxyMode {{ color: {ensure_wcag_fg(t('text'), card2)};"
            f" padding: {pad_y}px {pad_x}px; font-size: {f12}px; }}"
        )
        ctrl = self._controller
        if ctrl is not None and not ctrl._closed:
            for refresh_fn in (
                getattr(ctrl.auth_panel, "_refresh_icons", None),
                getattr(ctrl.cinema_stage, "_apply_styles", None),
                getattr(ctrl.web_bridge, "apply_theme", None),
            ):
                if callable(refresh_fn):
                    try:
                        refresh_fn()
                    except RuntimeError:
                        pass
        if self._detail_page is not None:
            try:
                self._detail_page._apply_qss()
            except RuntimeError:
                pass
        self.update()

    # --------------------------------------------------------- DbSectionPage protocol

    @property
    def api_client(self):
        ctrl = self._controller
        return ctrl.api_client if ctrl is not None else None

    @api_client.setter
    def api_client(self, value) -> None:
        ctrl = self._controller
        if ctrl is not None:
            ctrl.api_client = value

    @property
    def hybrid_client(self):
        ctrl = self._controller
        return ctrl.hybrid_client if ctrl is not None else None

    @property
    def panel_state(self) -> str:
        return self._panel_state

    def on_enter(self, params: dict | None = None) -> None:
        ctrl = self._controller
        if ctrl is None or ctrl._closed:
            return
        ctrl._start_mirror_discovery()
        ctrl._try_auto_relogin()
        if not self._catalog_started:
            self._catalog_started = True
            ctrl._load_catalog(ctrl._category_id, keyword=ctrl._keyword, page=ctrl._page)

    def on_leave(self) -> None:
        # 播放窗口与待解析任务均属于本板块：离开板块（含切换板块或门户关闭）一律取消并停播收起
        if self._detail_page is not None:
            self._detail_page.on_leave()
        ctrl = self._controller
        if ctrl is not None and not ctrl._closed:
            ctrl._cancel_detail_play()
            ctrl.player_window.stop_and_close()

    def shutdown(self) -> None:
        if self._db_section_shut:
            return
        self._db_section_shut = True
        unbind = self._unbind_theme
        self._unbind_theme = None
        if callable(unbind):
            try:
                unbind()
            except Exception:
                pass
        self._teardown_detail_page()
        ctrl = self._controller
        if ctrl is not None:
            try:
                ctrl.shutdown()
            except Exception as exc:
                _log_step("section", "shutdown", False, f"{type(exc).__name__}: {exc}")

    def closeEvent(self, event) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(event)

    def has_native_surface(self) -> bool:
        # 视频面在独立播放窗口里，板块自身没有原生视频面
        return False

    def open_cached_item(self, source_key: str, item_id: str, output_path: str) -> bool:
        ctrl = self._controller
        if self._db_section_shut or ctrl is None or ctrl._closed:
            return False
        return ctrl.open_cached_item(source_key, item_id, output_path)

    # --------------------------------------------------------- panel state

    def _fits_side(self) -> bool:
        return self._splitter.width() >= _STAGE_MIN_WIDTH + _PANEL_MIN_WIDTH + self._splitter.handleWidth()

    def _apply_panel(self) -> None:
        """Reflect ``_detail_page`` / ``_want_full`` / the available width in the splitter."""
        stage = self._controller.cinema_stage
        page = self._detail_page
        if page is None:
            self._panel_state = "closed"
            self._detail_host.hide()
            stage.show()
            return
        full = self._want_full or not self._fits_side()
        self._panel_state = "full" if full else "side"
        stage.setVisible(not full)
        self._detail_host.show()
        if not full:
            total = self._splitter.width() - self._splitter.handleWidth()
            width = max(_PANEL_MIN_WIDTH, min(self._panel_width, total - _STAGE_MIN_WIDTH))
            self._splitter.setSizes([total - width, width])
        page.set_expanded_mode(full)

    def _on_splitter_moved(self, _pos: int, _index: int) -> None:
        if self._panel_state == "side":
            self._panel_width = max(_PANEL_MIN_WIDTH, self._detail_host.width())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._detail_page is not None:
            self._apply_panel()

    def _set_panel_full(self, full: bool) -> None:
        if self._detail_page is None:
            return
        self._want_full = bool(full)
        self._apply_panel()

    def handle_escape(self) -> bool:
        # Esc 逐级消费：大图 → 整页还原为侧幕 → 关闭面板 → 收起网页登录 → False（交由门户退出）
        if self._detail_page is None:
            ctrl = self._controller
            if ctrl is not None and not ctrl._closed and ctrl.web_bridge.isVisible():
                ctrl._hide_web_view()
                return True
            return False
        if not self._detail_page.consume_escape():
            if self._panel_state == "full" and self._want_full and self._fits_side():
                self._set_panel_full(False)
            else:
                self._close_detail_view()
        return True

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape and self.handle_escape():
            event.accept()
            return
        super().keyPressEvent(event)

    # --------------------------------------------------------- detail panel

    def _on_stage_item_selected(self, item) -> None:
        movie_id = _movie_id_of(item)
        _log_step("cover", "click", bool(movie_id), "" if movie_id else "item has no movie id")
        if not movie_id:
            self._controller.auth_panel.set_status_text("影片缺少编号，请刷新目录后重试")
            return
        self._detail_history.clear()
        self._open_detail_view(movie_id, item=item)

    def _on_detail_movie_requested(self, movie_id: str) -> None:
        clean = str(movie_id or "").strip()
        if not clean or self._controller._closed:
            return
        if self._detail_item is not None:
            self._detail_history.append(self._detail_item)
            del self._detail_history[:-20]
        self._open_detail_view(clean)

    def _open_detail_view(self, movie_id: str, *, item: CinemaItem | None = None) -> None:
        ctrl = self._controller
        if ctrl is None or ctrl._closed:
            return
        client = ctrl._active_detail_client()
        if client is None:
            _log_step("detail", "open", False, "api client missing")
            ctrl.auth_panel.set_status_text("官方接口未就绪，请重新进入")
            return
        self._drop_detail_page()
        ctrl._cancel_detail_play()
        self._detail_item = item or _item_for_movie_id(movie_id)
        cached_path = ctrl._find_local_cached_video(movie_id, self._detail_item)
        try:
            detail_page = DbDetailPage(
                client, movie_id, self._detail_host,
                item=self._detail_item, image_fetcher=ctrl._fetch_poster_bytes,
                cached_path=cached_path,
            )
        except Exception as exc:  # a broken page must never be a silent black view
            _log_step("detail", "open", False, f"{type(exc).__name__}: {exc}")
            ctrl.auth_panel.set_status_text("详情打开失败，请重试。详情见运行日志。")
            self._detail_item = None
            self._apply_panel()
            return
        self._hook_detail_page_theme(detail_page)
        detail_page.request_play.connect(ctrl._on_detail_play_requested)
        detail_page.request_enqueue.connect(ctrl._on_detail_enqueue_requested)
        detail_page.review_action.connect(ctrl._on_detail_review_action)
        detail_page.request_preview.connect(ctrl._on_detail_preview_requested)
        detail_page.request_login.connect(ctrl._on_login_requested)
        detail_page.request_send_magnet.connect(ctrl._on_send_magnet_requested)
        detail_page.request_cross_portal_search.connect(self._on_detail_cross_portal_search)
        detail_page.detail_loaded.connect(ctrl._on_detail_page_loaded)
        detail_page.context_changed.connect(ctrl._sync_player_context)
        detail_page.request_movie.connect(self._on_detail_movie_requested)
        detail_page.request_prev.connect(lambda: self._step_movie(-1))
        detail_page.request_next.connect(lambda: self._step_movie(1))
        detail_page.request_expand.connect(self._set_panel_full)
        detail_page.request_close.connect(self._close_detail_view)
        self._detail_host.layout().addWidget(detail_page)
        self._detail_page = detail_page
        self._apply_panel()
        ctrl.cinema_stage.set_current_item(movie_id)
        ctrl.cinema_stage.ensure_visible(movie_id)
        self._sync_nav()
        detail_page.setFocus()
        _log_step("detail", "open", True, f"panel {self._panel_state}")

    def _on_detail_cross_portal_search(self, code: str) -> None:
        if self._db_section_shut or self._controller is None or self._controller._closed:
            return
        detail_obj = getattr(self._detail_page, "_detail", None) if self._detail_page is not None else None
        clean_code = extract_clean_movie_code(
            detail_obj,
            self._detail_item,
            fallback_number=str(code or ""),
        )
        if not clean_code:
            return
        _log_step("detail", "cross_portal_search", True, clean_code)
        self.cross_section_search_requested.emit(clean_code)

    def _sync_nav(self) -> None:
        page = self._detail_page
        if page is None:
            return
        stage = self._controller.cinema_stage
        cur = _movie_id_of(self._detail_item)
        can_prev = bool(self._detail_history) or stage.neighbor(cur, -1) is not None
        can_next = stage.neighbor(cur, 1) is not None
        if not can_prev:
            can_prev = self._at_edge(cur, -1) and stage.current_page > 1
        if not can_next:
            can_next = self._at_edge(cur, 1) and bool(stage.has_next_page)
        page.set_nav_enabled(can_prev, can_next)

    def _at_edge(self, movie_id: str, step: int) -> bool:
        items = [it for it in self._controller.cinema_stage.grid_model.all_items() if _movie_id_of(it)]
        return bool(items) and _movie_id_of(items[0 if step < 0 else -1]) == movie_id

    def _step_movie(self, step: int) -> None:
        stage = self._controller.cinema_stage
        if step < 0 and self._detail_history:
            prev = self._detail_history.pop()
            self._open_detail_view(_movie_id_of(prev), item=prev)
            return
        cur = _movie_id_of(self._detail_item)
        item = stage.neighbor(cur, step)
        if item is not None:
            self._open_detail_view(_movie_id_of(item), item=item)
        elif self._at_edge(cur, step) and (stage.has_next_page if step > 0 else stage.current_page > 1):
            self._pending_open = "first" if step > 0 else "last"
            self._detail_page.set_nav_enabled(False, False)
            self._controller._on_page_requested(stage.current_page + step)

    def _on_catalog_applied(self, ok: bool) -> None:
        pending, self._pending_open = self._pending_open, ""
        if self._detail_page is None:
            return
        items = [it for it in self._controller.cinema_stage.grid_model.all_items() if _movie_id_of(it)]
        if pending and ok and items:
            item = items[0 if pending == "first" else -1]
            self._open_detail_view(_movie_id_of(item), item=item)
            return
        self._controller.cinema_stage.set_current_item(_movie_id_of(self._detail_item))
        self._sync_nav()

    def _close_detail_view(self) -> None:
        self._teardown_detail_page()
        self._controller._cancel_detail_play()
        self._controller.cinema_stage.set_current_item("")
        self.setFocus()

    def _drop_detail_page(self) -> None:
        page, self._detail_page = self._detail_page, None
        self._detail_item = None
        if page is None:
            return
        try:
            page.shutdown()
        except Exception as exc:
            _log_step("detail", "shutdown", False, f"{type(exc).__name__}: {exc}")
        page.hide()
        self._detail_host.layout().removeWidget(page)
        page.deleteLater()

    def _teardown_detail_page(self) -> None:
        self._drop_detail_page()
        self._detail_history.clear()
        self._pending_open = ""
        self._want_full = False
        self._apply_panel()


def _mount_javdb_section(portal) -> JavdbSectionPage | None:
    """JavDB 板块 factory 接缝（db_portal 注册处惰性调用；模块级、monkeypatch 友好）。"""
    host = _resolve_studio_host(portal)
    return JavdbSectionPage(host=host)


class _WorkspaceClientProxy:
    """Dynamic data client facade shared by ``DbDetailPage`` and workspace workers.

    Routes through ``JavdbHybridClient`` whenever an authenticated web/cookie
    session is active or the workspace holds a real ``JavdbApiClient`` (or
    ``None``). When legacy tests monkeypatch ``controller.api_client`` /
    ``page.api_client`` with a custom stub while unauthenticated, delegates
    directly to that stub so monkeypatched stub contracts stay intact.
    """

    def __init__(self, controller: _JavdbWorkspaceController) -> None:
        self._controller = controller

    def _target(self):
        ctrl = self._controller
        session = ctrl.session_store
        if session is not None and session.has_web_authenticated_session():
            return ctrl.hybrid_client
        api = ctrl.api_client
        if api is None or isinstance(api, _REAL_JAVDB_API_CLIENT_CLS):
            return ctrl.hybrid_client
        return api

    def __getattr__(self, name: str):
        return getattr(self._target(), name)


class _JavdbWorkspaceController(QObject):
    """Coordinates isolated session, transport, auth bar, cinema stage, player window, and web bridge."""

    catalog_applied = Signal(bool)

    def __init__(
        self,
        surface: QWidget,
        layout: QVBoxLayout,
        *,
        host: QWidget | None = None,
    ) -> None:
        super().__init__(surface)
        # J2：宿主从 Dialog 换成显式注入的 surface（板块页）；host 提供 StudioWindow
        # 的 settings 通道（portal studio.s），全局代理 getter 不再猜 parent。
        self.surface = surface
        self._layout = layout
        self._closed = False
        self._category_id = "home"
        self._keyword = ""
        self._page = 1
        self._catalog_gen = 0
        self._detail_gen = 0
        self._html_req_id = 0
        self._catalog_worker: FnWorker | None = None
        self._detail_worker: FnWorker | None = None
        self._login_worker: FnWorker | None = None
        self._startup_worker: FnWorker | None = None
        self._startup_discovery_started = False
        self._login_dialog: JavdbLoginDialog | None = None
        self._auto_login_secret: list[str] | None = None
        self._current_detail: JavdbDetailResult | None = None
        self._detail_cache_lock = threading.Lock()
        self._detail_cache: OrderedDict[str, tuple[float, dict]] = OrderedDict()
        self._catalog_cache_lock = threading.Lock()
        self._catalog_cache: OrderedDict[tuple[str, str, int, str], tuple[float, JavdbCatalogResult]] = OrderedDict()
        self._catalog_swr_key: tuple[str, str, int, str] | None = None
        self._displayed_catalog_key: tuple[str, str, int, str] | None = None
        self._catalog_timeout_s: float = _INTERACTIVE_CATALOG_TIMEOUT_S
        self._catalog_pending_meta: tuple[int, tuple[str, str, int, str], int, bool] | None = None
        self._catalog_deadline_timer = QTimer(self)
        self._catalog_deadline_timer.setSingleShot(True)
        self._catalog_deadline_timer.timeout.connect(self._on_catalog_timeout)
        self._host_window = host
        self._login_note = ""  # 自动登录提示文案；不让随后的目录状态文案盖掉

        self.session_store = JavdbSessionStore()
        self.transport = JavdbTransport(
            self.session_store,
            global_proxy_getter=_make_global_proxy_getter(host),
            timeout=_INTERACTIVE_CATALOG_TIMEOUT_S,
        )
        # Official mobile API client (jdforrepam.com) paired with JavdbHybridClient
        # so Built-in Web Login / Cookie Login sessions seamlessly use official mirrors.
        self._api_client = JavdbApiClient(proxy_getter=self.transport.effective_proxy)
        self.hybrid_client = JavdbHybridClient(
            self._api_client,
            self.transport,
            self.session_store,
            api_client_getter=lambda: self._api_client,
        )
        self._data_client = _WorkspaceClientProxy(self)
        raw_api_timeout = getattr(self._api_client, "_timeout", None)
        if isinstance(raw_api_timeout, (int, float)) and float(raw_api_timeout) > _INTERACTIVE_CATALOG_TIMEOUT_S:
            try:
                self._api_client._timeout = float(_INTERACTIVE_CATALOG_TIMEOUT_S)
            except Exception:
                pass
        if self.session_store.api_token():
            self._api_client.set_token(self.session_store.api_token())

        # J6: B2↔B4 软依赖在 Wave C 转硬 —— controller 侧直接持有凭据存取（DPAPI
        # 解密仅用于自动重登录；token 仍然恒 RAM-only）。
        self.cred_store: JavdbCredentialStore | None = None
        try:
            self.cred_store = JavdbCredentialStore()
        except Exception:
            self.cred_store = None

        # 1. Top auth / navigation / proxy bar（J6：会话提示 label 已并入 auth_panel）
        self.auth_panel = JavdbAuthPanel(surface)
        self.auth_panel.set_status_text(_READY)
        layout.addWidget(self.auth_panel)

        # 2. v0.90：海报墙（左）+ 详情面板（右，由板块页加入）；播放器在独立窗口
        self.cinema_splitter = QSplitter(Qt.Horizontal, surface)
        self.cinema_splitter.setObjectName("javdbBrowseSplitter")
        self.cinema_splitter.setChildrenCollapsible(False)
        self.cinema_splitter.setHandleWidth(6)
        self.cinema_stage = JavdbCinemaStage(
            poster_fetcher=self._fetch_poster_bytes,
            parent=self.cinema_splitter,
        )
        self.cinema_stage.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.cinema_stage.setMinimumWidth(_STAGE_MIN_WIDTH)
        self.cinema_splitter.addWidget(self.cinema_stage)
        layout.addWidget(self.cinema_splitter, 1)
        self.player_window = JavdbPlayerWindow(self.transport.effective_proxy, parent_window=host or surface)
        self.player_host = self.player_window.host

        # 3. J6/A12 方案 A：browser tab 整体退役，web_bridge 转 headless —— 不进布局、
        #    永不显示、启动不再 open_login()；仅保留 request_html / current_url 的
        #    HTML 兜底与 profile 卫生能力，且自含于板块内、不外溢门户契约（A07 J8）。
        self.web_bridge = JavdbWebBridge(self.session_store, surface)
        self.web_bridge.hide()

        self._wire_signals()
        self._expose_on_page()

    @property
    def api_client(self):
        return self._api_client

    @api_client.setter
    def api_client(self, value) -> None:
        self._api_client = value
        hybrid = getattr(self, "hybrid_client", None)
        if hybrid is not None:
            hybrid.api_client = value

    def _active_detail_client(self):
        if self._closed:
            return None
        if self.session_store.has_web_authenticated_session():
            if self.hybrid_client is not None and not self.hybrid_client.is_closed():
                return self._data_client
        if self._api_client is None:
            return None
        return self._data_client

    def _start_mirror_discovery(self) -> None:
        """Silently discover official mirrors from /api/v1/startup in the background."""
        if self._closed or self._startup_discovery_started:
            return
        self._startup_discovery_started = True
        api = self._api_client
        hybrid = self.hybrid_client
        if api is None or hybrid is None or hybrid.is_closed():
            return
        if not callable(getattr(api, "startup", None)):
            return

        def _work(stop: Callable[[], bool]) -> list[str]:
            def _cancelled() -> bool:
                return self._closed or stop()

            if _cancelled():
                return []
            try:
                payload = hybrid.startup(cancel_check=_cancelled)
            except Exception:
                return []
            if _cancelled():
                return []
            if isinstance(payload, Mapping):
                discovered: list[str] = []
                try:
                    discovered.extend(extract_official_mirrors_from_startup(payload))
                except Exception:
                    pass
                try:
                    api_hosts = extract_official_api_hosts_from_startup(payload)
                    if api_hosts:
                        reg_fn = getattr(api, "register_backup_hosts", None)
                        if callable(reg_fn):
                            reg_fn(api_hosts)
                        for host_item in api_hosts:
                            if host_item not in discovered:
                                discovered.append(host_item)
                except Exception:
                    pass
                return discovered
            return []

        startup_worker = FnWorker(_work, parent=None, abandon=True)
        self._startup_worker = startup_worker
        QObject.connect(
            startup_worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=startup_worker: self._on_mirror_discovery_done(wk, res, err),
            Qt.QueuedConnection,
        )
        startup_worker.start()

    def _on_mirror_discovery_done(self, worker: FnWorker, res: object, err: object) -> None:
        if worker is self._startup_worker:
            self._startup_worker = None
        self._release_worker(worker)
        if self._closed or err:
            return
        if isinstance(res, (list, tuple)) and res:
            _log_step("mirrors", "startup", True, f"discovered={len(res)}")

    def _expose_on_page(self) -> None:
        # J7：_expose_on_dialog → _expose_on_page；属性挂到板块页上
        # （page.mode_tabs / page.mode_bar / page.mode_segment 随 J6 退役消失，测试对账）
        surface = self.surface
        surface._controller = self
        surface.cinema_splitter = self.cinema_splitter
        surface.session_store = self.session_store
        surface.transport = self.transport
        surface.auth_panel = self.auth_panel
        surface.cinema_stage = self.cinema_stage
        surface.player_host = self.player_host
        surface.web_bridge = self.web_bridge
        surface.player_window = self.player_window

        surface._javdb_session = self.session_store
        surface._javdb_transport = self.transport
        surface._javdb_auth_panel = self.auth_panel
        surface._javdb_cinema_stage = self.cinema_stage
        surface._javdb_player_host = self.player_host
        surface._javdb_web_bridge = self.web_bridge

    def _wire_signals(self) -> None:
        # Auth panel（J6：登录入口换绑 javdbLoginAccount，信号沿用 login_requested）
        self.auth_panel.home_requested.connect(self._on_home_requested)
        self.auth_panel.login_requested.connect(self._on_login_requested)
        self.auth_panel.logout_requested.connect(self._on_logout_requested)
        self.auth_panel.proxy_changed.connect(self._on_proxy_changed)
        self.auth_panel.refresh_requested.connect(self._on_refresh_requested)
        self.auth_panel.external_requested.connect(self._on_open_external)

        # Web bridge（J6 方案 A headless + 内置网页登录会话接管）
        self.web_bridge.page_state_changed.connect(self._on_web_page_state_changed)
        self.web_bridge.auth_changed.connect(self._on_web_auth_changed)
        self.web_bridge.html_snapshot_ready.connect(self._on_html_snapshot_ready)
        self.web_bridge.open_external_requested.connect(self._on_open_external)
        if hasattr(self.web_bridge, "sync_requested"):
            self.web_bridge.sync_requested.connect(self._on_home_requested)
        if hasattr(self.web_bridge, "login_succeeded"):
            self.web_bridge.login_succeeded.connect(self._on_web_login_succeeded)
        if hasattr(self.web_bridge, "login_cancelled"):
            self.web_bridge.login_cancelled.connect(self._on_web_login_cancelled)

        # Cinema stage（J6：item_selected 由板块页接管 → DbDetailPage 挂载）
        self.cinema_stage.category_selected.connect(self._on_category_selected)
        self.cinema_stage.search_submitted.connect(self._on_search_submitted)
        self.cinema_stage.page_requested.connect(self._on_page_requested)
        self.cinema_stage.login_requested.connect(self._on_login_requested)
        self.cinema_stage.retry_requested.connect(self._on_retry_requested)

        # Player host
        self.player_host.playback_verified.connect(self._on_playback_verified)
        self.player_host.playback_error_classified.connect(self._on_playback_error_classified)
        self.player_window.resolve_requested.connect(self._on_player_resolve_requested)
        self.player_window.closed.connect(self._cancel_detail_play)
        self.player_window.send_magnet_requested.connect(self._on_send_magnet_requested)
        self.player_window.login_requested.connect(self._on_login_requested)
        self.player_window.status_message.connect(self._on_player_status)
        if hasattr(self.player_window, "cache_requested"):
            self.player_window.cache_requested.connect(self._on_player_cache_requested)

    # ------------------------------------------------------------------ Poster fetch helper
    def _fetch_poster_bytes(self, url: str) -> bytes:
        if self._closed:
            return b""
        return self.transport.fetch_poster_bytes(url)

    # ------------------------------------------------------------------ Auth bar actions
    def _on_home_requested(self) -> None:
        # J6/A12：browser tab 退役后「首页」不再开官方网页，回到目录首页
        if self._closed:
            return
        self._hide_web_view()
        self._cancel_detail_play()
        self._category_id = "home"
        self._keyword = ""
        self._page = 1
        self._load_catalog("home", keyword="", page=1)

    def _on_login_requested(self) -> None:
        # J6 登录换绑双入口之一（auth 栏 javdbLoginAccount / cinema EmptyState CTA
        # 都汇到 login_requested）→ 软件内登录对话框（B4 JavdbLoginDialog）
        if self._closed:
            return
        self._open_login_dialog()

    def _build_login_dialog(self):
        kwargs: dict[str, object] = {
            "client": self.api_client,
            "creds": self.cred_store,
            "device_uuid": self.session_store.api_device_uuid() or "",
        }
        try:
            sig = inspect.signature(JavdbLoginDialog)
            params = sig.parameters
            accepts_varkw = any(
                param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
            )
            if accepts_varkw or "session" in params:
                kwargs["session"] = self.session_store
            if accepts_varkw or "transport" in params:
                kwargs["transport"] = self.transport
        except (TypeError, ValueError):
            kwargs["session"] = self.session_store
            kwargs["transport"] = self.transport
        return JavdbLoginDialog(self.surface, **kwargs)

    def _open_login_dialog(self) -> None:
        if self._closed or self._login_dialog is not None:
            return
        dialog = self._build_login_dialog()
        dialog.login_succeeded.connect(self._on_login_dialog_succeeded)
        if hasattr(dialog, "cookie_login_succeeded"):
            dialog.cookie_login_succeeded.connect(self._on_cookie_login_succeeded)
        if hasattr(dialog, "web_login_requested"):
            dialog.web_login_requested.connect(
                lambda d=dialog: self._on_web_login_requested(d)
            )
        self._login_dialog = dialog
        try:
            dialog.exec()
        finally:
            self._login_dialog = None
            try:
                dialog.deleteLater()
            except RuntimeError:
                pass

    def _on_web_login_requested(self, dialog: object | None = None) -> None:
        if dialog is not None:
            try:
                reject = getattr(dialog, "reject", None)
                if callable(reject):
                    reject()
                else:
                    close = getattr(dialog, "close", None)
                    if callable(close):
                        close()
            except RuntimeError:
                pass
        if self._closed:
            return
        if self.web_bridge is not None and self.web_bridge.is_available:
            self._reveal_web_view()
            self.web_bridge.open_login()
            self.auth_panel.set_status_text("已在内置网页打开登录页，完成后点击检查并返回")
        else:
            self.auth_panel.set_status_text("当前精简环境不支持内置网页，请使用访问令牌登录")

    def _reveal_web_view(self) -> None:
        if self._closed or self.web_bridge is None:
            return
        if self._layout.indexOf(self.web_bridge) < 0:
            self._layout.addWidget(self.web_bridge, 1)
        self.cinema_splitter.hide()
        set_tb = getattr(self.web_bridge, "set_toolbar_visible", None)
        if callable(set_tb):
            set_tb(True)
        self.web_bridge.show()
        self.web_bridge.raise_()

    def _hide_web_view(self) -> None:
        if self.web_bridge is not None:
            end_login = getattr(self.web_bridge, "end_login", None)
            if callable(end_login):
                try:
                    end_login()
                except RuntimeError:
                    pass
            try:
                self.web_bridge.hide()
            except RuntimeError:
                pass
        if not self._closed:
            try:
                self.cinema_splitter.show()
            except RuntimeError:
                pass

    def _on_web_login_cancelled(self) -> None:
        if self._closed:
            return
        self._hide_web_view()
        self.auth_panel.set_busy(False)
        if self.session_store.api_token() or self.session_store.has_web_authenticated_session():
            hint = (
                self.session_store.account_hint
                or self.session_store.web_user_label()
                or _WEB_SESSION_LABEL
            )
            self._set_auth_state_safe(True, hint)
        else:
            self._set_auth_state_safe(False, "")
            if self._login_note:
                self.auth_panel.set_status_text(self._login_note)

    def _on_web_login_succeeded(self, user_label: str = "") -> None:
        if self._closed:
            return
        self._hide_web_view()
        self._apply_web_auth_success(user_label, source="web")

    def _on_cookie_login_succeeded(self, user_label: str = "") -> None:
        if self._closed:
            return
        self._hide_web_view()
        self._apply_web_auth_success(user_label, source="cookie")

    def _apply_web_auth_success(self, user_label: str = "", *, source: str = "web") -> None:
        if self._closed:
            return
        self._login_note = ""
        raw_label = (
            str(user_label or "").strip()
            or self.session_store.web_user_label()
            or self.session_store.account_hint
        )
        safe_label = redact_portal_text(raw_label).strip()
        if not self.session_store.has_web_authenticated_session():
            self.session_store.set_web_authenticated(True, user_label=safe_label)
        elif safe_label and not self.session_store.web_user_label():
            self.session_store.set_web_authenticated(
                True,
                user_label=safe_label,
                site_base_url=self.session_store.preferred_site_base_url(),
            )
        if safe_label:
            self.session_store.set_account_hint(safe_label)
        self.auth_panel.set_busy(False)
        self._set_auth_state_safe(True, safe_label or _WEB_SESSION_LABEL)
        self._sync_remember_hint()
        self._clear_detail_cache()
        self._clear_catalog_cache()
        if self.hybrid_client is not None:
            self.hybrid_client.clear_html_cache()
        _log_step("auth", f"{source}_login", True, "web session applied (RAM only)")
        page = self._detail_page()
        if page is not None:
            page.reload()
        self._load_catalog(
            self._category_id,
            keyword=self._keyword,
            page=self._page,
            force_refresh=True,
        )

    def _on_login_dialog_succeeded(self, token: str, device_uuid: str, username: str) -> None:
        # B4 对话框已完成 client.login；controller 侧走既有登录流水线（token RAM-only）
        self._hide_web_view()
        self._apply_login_success(token, device_uuid, username)

    def _set_auth_state_safe(self, authenticated: bool, account_hint: str = "") -> None:
        safe_hint = redact_portal_text(account_hint).strip()
        web_only = (
            bool(authenticated)
            and not self.session_store.api_token()
            and self.session_store.has_web_authenticated_session()
        )
        display_hint = safe_hint or (_WEB_SESSION_LABEL if web_only else "")
        self.auth_panel.set_auth_state(bool(authenticated), display_hint)
        if authenticated:
            if web_only:
                if safe_hint and safe_hint != _WEB_SESSION_LABEL:
                    self.auth_panel.set_status_text(f"已登录（{_WEB_SESSION_LABEL}） · {safe_hint}")
                else:
                    self.auth_panel.set_status_text(f"已登录（{_WEB_SESSION_LABEL}）")
            else:
                self.auth_panel.set_status_text(f"已登录 · {safe_hint}" if safe_hint else f"已登录 · {_READY}")
        else:
            self.auth_panel.set_status_text(f"未登录 · {_READY}")

    def _apply_login_success(self, token: str, device_uuid: str, username: str) -> None:
        # 既有登录流水线（原 _on_login_worker_done 成功分支，逐句保留语义）
        if self._closed:
            return
        self._login_note = ""
        register_secret(token)
        register_secret(username)
        self.session_store.set_api_auth(token, device_uuid=device_uuid, account_hint=username)
        if self.api_client is not None:
            self.api_client.set_token(token)
        self._set_auth_state_safe(True, self.session_store.account_hint or username)
        self.auth_panel.set_status_text("已登录，可搜索、收藏和播放")
        self._sync_remember_hint()
        self._clear_detail_cache()
        self._clear_catalog_cache()
        if self.hybrid_client is not None:
            self.hybrid_client.clear_html_cache()
        _log_step("auth", "login", True, "token applied (RAM only)")
        page = self._detail_page()
        if page is not None:  # 在详情页里登录：原地重载，不用退回目录再点一次
            page.reload()
        self._load_catalog(self._category_id, keyword=self._keyword, page=self._page)

    def _sync_remember_hint(self) -> None:
        # J6/A12：记住密码后 auth 栏会话提示切到加密保存口径
        remembered = False
        store = self.cred_store
        if store is not None:
            try:
                creds = store.load_credentials()
                remembered = bool(
                    creds is not None
                    and getattr(creds, "remember", False)
                    and getattr(creds, "username", "")
                )
            except Exception:
                remembered = False
        try:
            self.auth_panel.set_remembered_hint(remembered)
        except Exception:
            pass

    def _try_auto_relogin(self) -> None:
        # J6 自动重登录闭环：未登录且 DPAPI 凭据 remember=True → client.login；
        # 已有网页/Cookie 会话时跳过旧版密码自动重登录；明文密码用后立即清缓冲
        if self._closed or self._login_worker is not None:
            return
        if self.session_store.api_token() or self.session_store.has_web_authenticated_session():
            return
        store = self.cred_store
        if store is None:
            return
        try:
            creds = store.load_credentials()
        except Exception as exc:
            _log_step("auth", "load_credentials", False, type(exc).__name__)
            return
        if creds is None:
            _log_step("auth", "load_credentials", True, "nothing remembered")
            return
        username = str(getattr(creds, "username", "") or "")
        device_uuid = str(getattr(creds, "device_uuid", "") or "")
        remember = bool(getattr(creds, "remember", False))
        password = str(getattr(creds, "password", "") or "")
        if not (remember and username and password):
            return
        client = self.api_client
        if client is None:
            return
        if device_uuid:
            client.set_device_uuid(device_uuid)
        if isinstance(client, _REAL_JAVDB_API_CLIENT_CLS) and callable(
            getattr(client, "fetch_login_captcha", None)
        ):
            safe_user = redact_portal_text(username).strip()
            self._login_note = (
                f"已记住账号 {safe_user}，点击「登录」输入图形验证码即可"
                if safe_user
                else _CAPTCHA_LOGIN_PROMPT
            )
            self.auth_panel.set_status_text(self._login_note)
            return
        self.auth_panel.set_busy(True, "正在自动登录…")

        secret_cell: list[str] = [password]
        self._auto_login_secret = secret_cell

        def _work(stop: Callable[[], bool]):
            pwd = secret_cell[0]
            secret_cell[0] = ""  # 明文密码仅进入本次调用，用后立即清缓冲
            if secret_cell is self._auto_login_secret:
                self._auto_login_secret = None

            def _cancelled() -> bool:
                return self._closed or stop()

            if _cancelled():
                raise JavdbApiError("已取消", state=JavdbPageState.NETWORK_ERROR)
            try:
                token, _info = client.login(username, pwd)
            except JavdbApiError as exc:
                if _is_upgrade_required_error(exc):
                    return ("upgrade_required", _clean_err(exc))
                raise
            return (token, device_uuid or uuid.uuid4().hex)

        worker = FnWorker(_work, parent=None, abandon=True)
        self._login_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, wk=worker, u=username: self._on_auto_relogin_done(wk, res, err, u),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_auto_relogin_done(
        self,
        worker: FnWorker,
        res: object,
        err: object,
        username: str,
    ) -> None:
        if worker is self._login_worker:
            self._login_worker = None
        self._release_worker(worker)
        self._auto_login_secret = None
        if self._closed:
            return
        self.auth_panel.set_busy(False)
        if (
            isinstance(res, tuple)
            and len(res) == 2
            and res[0] == "upgrade_required"
        ) or (err and _is_upgrade_required_error(err)):
            _log_step("auth", "auto_relogin", False, "UpgradeRequired -> web/cookie prompt")
            self._login_note = _CALM_LOGIN_PROMPT
            self.auth_panel.set_status_text(self._login_note)
            return
        if err or not isinstance(res, tuple) or len(res) != 2:
            reason = _clean_err(err) or "接口未返回令牌"
            _log_step("auth", "auto_relogin", False, reason)
            self._login_note = f"自动登录失败（{reason}），可重新登录"
            self.auth_panel.set_status_text(self._login_note)
            return
        _log_step("auth", "auto_relogin", True)
        token, device_uuid = res
        self._apply_login_success(token, device_uuid, username)

    def _on_logout_requested(self) -> None:
        if self._closed:
            return
        self._hide_web_view()
        self._cancel_workers()
        self._set_play_busy(False)
        self._login_note = ""
        self.player_window.stop_and_close()
        self._current_detail = None
        self._clear_detail_cache()
        self._clear_catalog_cache()
        if self.hybrid_client is not None:
            try:
                self.hybrid_client.clear_html_cache()
            except Exception:
                pass
        try:
            self.cinema_stage.clear_stage()
        except Exception:
            pass
        self.session_store.clear(remove_dpapi_file=False)
        if self.api_client is not None:
            try:
                self.api_client.clear_token()
            except Exception:
                pass
        self._set_auth_state_safe(False, "")
        self._sync_remember_hint()
        if self.web_bridge.is_available:
            # J6/A12 方案 A：headless profile 卫生（deleteAllCookies 保留），
            # 退役的 open_login() 不再调用
            try:
                view = self.web_bridge.view_widget()
                page = view.page() if view is not None else None
                profile = page.profile() if page is not None else None
                cookie_store = profile.cookieStore() if profile is not None else None
                if cookie_store is not None:
                    cookie_store.deleteAllCookies()
            except Exception:
                pass

    def _on_proxy_changed(self, mode: str, custom_proxy: str) -> None:
        if self._closed:
            return
        self._clear_catalog_cache()
        effective = self.transport.set_proxy_config(mode, custom_proxy)
        if mode == "custom" and custom_proxy.strip() and effective is None:
            self.auth_panel.set_status_text("代理地址无效：仅支持 http(s):// 或 socks5(h)://")
        elif mode == "direct":
            self.auth_panel.set_status_text("网络模式：工作区直连")
        elif mode == "custom":
            self.auth_panel.set_status_text("网络模式：工作区自定义代理")
        else:
            self.auth_panel.set_status_text("网络模式：跟随全局代理")
        # Also apply proxy to QtWebEngine browser and reload page
        if self.web_bridge.is_available:
            self.web_bridge.set_proxy_config(mode, custom_proxy)
            reload_act = self.web_bridge.page_action("reload")
            if reload_act is not None:
                reload_act.trigger()

    def _on_refresh_requested(self) -> None:
        if self._closed:
            return
        self._load_catalog(self._category_id, keyword=self._keyword, page=self._page, force_refresh=True)

    def _on_retry_requested(self) -> None:
        if self._closed:
            return
        self._load_catalog(self._category_id, keyword=self._keyword, page=self._page, force_refresh=True)

    # ------------------------------------------------------------------ Detail page helpers
    def _detail_page(self) -> DbDetailPage | None:
        return getattr(self.surface, "_detail_page", None)

    def _find_local_cached_video(
        self,
        movie_id: str,
        item_or_detail: object = None,
    ) -> Path | None:
        """Look up a verified non-empty local cached video for *movie_id* without writing to disk."""
        if self._closed:
            return None
        try:
            from ...core.db_cache_manager import shared_portal_cache_manager

            mgr = shared_portal_cache_manager()
        except Exception:  # noqa: BLE001
            return None
        find_fn = getattr(mgr, "find_cached_path", None)
        if not callable(find_fn):
            return None

        cand_ids: list[str] = []
        raw_mid = str(movie_id or "").strip()
        if raw_mid:
            cand_ids.append(raw_mid)
        if item_or_detail is not None:
            for raw_val in (
                getattr(item_or_detail, "vod_id", ""),
                getattr(item_or_detail, "key", ""),
                extract_clean_movie_code(item_or_detail, fallback_number=raw_mid),
            ):
                tok = str(raw_val or "").strip()
                if tok and tok not in cand_ids:
                    cand_ids.append(tok)
                if ":" in tok:
                    tail = tok.rsplit(":", 1)[-1].strip()
                    if tail and tail not in cand_ids:
                        cand_ids.append(tail)
        source_keys: list[str] = [_SECTION_KEY]
        src_attr = str(getattr(item_or_detail, "source_id", "") or "").strip()
        if src_attr and src_attr not in source_keys:
            source_keys.append(src_attr)

        for src_key in source_keys:
            for cid in cand_ids:
                try:
                    found = find_fn(_SECTION_KEY, src_key, cid)
                except Exception:  # noqa: BLE001
                    continue
                if found is not None:
                    p = Path(found)
                    try:
                        if p.is_file() and p.stat().st_size > 0:
                            return p
                    except OSError:
                        continue
        return None

    def _on_detail_page_loaded(self, movie_id: object, payload: object) -> None:
        self._cache_detail_payload(movie_id, payload)
        page = self._detail_page()
        if page is not None and not page.is_locally_cached:
            mid = str(movie_id or "").strip()
            found = self._find_local_cached_video(mid, payload)
            if found is not None:
                page.set_local_cache_path(found)

    def _cache_detail_payload(self, movie_id: object, payload: object) -> None:
        mid = str(movie_id or "").strip()
        if self._closed or not mid or not isinstance(payload, Mapping) or not payload:
            return
        snapshot = dict(payload)
        now = time.monotonic()
        with self._detail_cache_lock:
            self._detail_cache[mid] = (now, snapshot)
            self._detail_cache.move_to_end(mid)
            while len(self._detail_cache) > _DETAIL_CACHE_MAX:
                self._detail_cache.popitem(last=False)

    def _get_cached_detail(self, movie_id: str) -> dict | None:
        mid = str(movie_id or "").strip()
        if not mid:
            return None
        now = time.monotonic()
        with self._detail_cache_lock:
            entry = self._detail_cache.get(mid)
            if entry is None:
                return None
            ts, payload = entry
            if (now - ts) > _DETAIL_CACHE_TTL_S:
                self._detail_cache.pop(mid, None)
                return None
            self._detail_cache.move_to_end(mid)
            return dict(payload)

    def _clear_detail_cache(self) -> None:
        with self._detail_cache_lock:
            self._detail_cache.clear()

    def set_catalog_timeout_s(self, timeout_s: float) -> None:
        """Configure interactive catalog/search timeout budget in seconds (RAM-only)."""
        budget = max(0.05, float(timeout_s))
        self._catalog_timeout_s = budget
        if self.api_client is not None and isinstance(getattr(self.api_client, "_timeout", None), (int, float)):
            try:
                self.api_client._timeout = budget
            except Exception:
                pass
        if isinstance(getattr(self.transport, "_timeout", None), (int, float)):
            try:
                self.transport._timeout = budget
            except Exception:
                pass

    def _catalog_cache_key(
        self,
        category_id: str,
        *,
        keyword: str = "",
        page: int = 1,
    ) -> tuple[str, str, int, str]:
        clean_kw = str(keyword or "").strip()
        clean_cat = str(category_id or "home").strip() or "home"
        mode = "search" if clean_kw else ("api" if self._api_available() else "html")
        flt = "" if clean_kw else clean_cat
        return (mode, flt, max(1, int(page or 1)), clean_kw)

    def _get_cached_catalog(self, key: tuple[str, str, int, str]) -> JavdbCatalogResult | None:
        if self._closed:
            return None
        now = time.monotonic()
        with self._catalog_cache_lock:
            entry = self._catalog_cache.get(key)
            if entry is None:
                return None
            ts, result = entry
            if (now - ts) > _CATALOG_CACHE_TTL_S:
                self._catalog_cache.pop(key, None)
                return None
            self._catalog_cache.move_to_end(key)
            return result

    def _put_cached_catalog(self, key: tuple[str, str, int, str], result: JavdbCatalogResult) -> None:
        if self._closed or result.state != JavdbPageState.OK or not result.items:
            return
        now = time.monotonic()
        with self._catalog_cache_lock:
            self._catalog_cache[key] = (now, result)
            self._catalog_cache.move_to_end(key)
            while len(self._catalog_cache) > _CATALOG_CACHE_MAX:
                self._catalog_cache.popitem(last=False)

    def _clear_catalog_cache(self) -> None:
        with self._catalog_cache_lock:
            self._catalog_cache.clear()
        self._catalog_swr_key = None
        self._displayed_catalog_key = None

    def _notify(self, text: str, level: str = "info") -> None:
        """Status line plus, when a detail page is open, a notice on that page."""
        clean = redact_portal_text(text)
        if clean:
            self.auth_panel.set_status_text(clean)
        page = self._detail_page()
        if page is not None:
            page.show_notice(clean, level)

    def _set_play_busy(self, busy: bool) -> None:
        page = self._detail_page()
        if page is not None:
            page.set_play_busy(bool(busy))

    def _cancel_detail_play(self) -> None:
        """Drop a pending play resolution (it belongs to the detail page being left)."""
        self._detail_gen += 1
        worker, self._detail_worker = self._detail_worker, None
        self._release_worker(worker)
        if not self._closed:
            self._set_play_busy(False)

    def _on_open_external(self) -> None:
        if self._closed:
            return
        current_url = self.web_bridge.current_url() if self.web_bridge is not None else QUrl()
        target = _external_url(current_url)
        if (
            target.toString() == _LOGIN_URL
            and self._current_detail is not None
            and self._current_detail.item is not None
        ):
            detail_url = str(self._current_detail.item.detail_url or "").strip()
            if detail_url:
                target = _external_url(QUrl(detail_url))
        if not QDesktopServices.openUrl(target):
            self.auth_panel.set_status_text("未能打开系统默认浏览器。")

    # ------------------------------------------------------------------ Web bridge callbacks
    def _on_web_page_state_changed(self, state_code: str, display_text: str) -> None:
        if self._closed:
            return
        clean_text = redact_portal_text(display_text or _READY)
        code = str(state_code or "").strip().lower()
        if code == "loading":
            self.auth_panel.set_busy(True, clean_text)
            return
        self.auth_panel.set_busy(False)
        if code and code != JavdbPageState.OK.value:
            self.auth_panel.set_access_state(code, clean_text)
        else:
            self.auth_panel.set_status_text(clean_text)

    def _on_web_auth_changed(self, authenticated: bool, account_hint: str) -> None:
        if self._closed:
            return
        safe_hint = redact_portal_text(account_hint).strip()
        if safe_hint:
            self.session_store.set_account_hint(safe_hint)
        is_authed = (
            bool(authenticated)
            or bool(self.session_store.api_token())
            or bool(self.session_store.has_web_authenticated_session())
        )
        self._set_auth_state_safe(
            is_authed,
            safe_hint or self.session_store.account_hint or self.session_store.web_user_label(),
        )

    def _handoff_stream_to_player(
        self,
        stream_url: str,
        is_preview: bool,
        *,
        captured_detail: JavdbDetailResult | None = None,
    ) -> bool:
        norm_url = _normalize_candidate_url(stream_url)
        if not norm_url:
            _log_step("play", "handoff", False, "empty stream url")
            self._notify("缺少播放地址，无法播放", "err")
            return False
        base_detail = captured_detail if captured_detail is not None else self._current_detail
        item = base_detail.item if base_detail is not None else None
        if item is None:
            item = _fallback_item_from_url(self.web_bridge.current_url())
        merged = merge_dynamic_stream_url(
            base_detail,
            norm_url,
            is_preview=bool(is_preview),
            fallback_item=item,
        )
        want = "preview" if is_preview else "full"
        pool = [entry for entry in merged.streams if entry.kind == want]
        index = next((i for i, entry in enumerate(pool) if entry.url == norm_url), -1)
        if index < 0:  # the merge canonicalizes URLs (fragment, host case, default port)
            path = urlsplit(norm_url).path
            index = next((i for i, entry in enumerate(pool) if urlsplit(entry.url).path == path), -1)
        if index < 0:
            _log_step("play", "handoff", False, f"stream url rejected: {redact_portal_text(norm_url)}")
            self._notify("播放地址被拒绝，仅支持公网 HTTPS", "err")
            return False
        item = merged.item or item
        self._current_detail = merged
        referer = _safe_referer(pool[index].referer or item.detail_url)
        started = self.player_window.play(
            item,
            pool,
            index=index,
            is_preview=bool(is_preview),
            headers_for=lambda url: build_stream_headers(self.session_store, url, referer=referer),
        )
        _log_step("play", "handoff", started is not False, f"{want} candidates={len(pool)}")
        self._sync_player_context()
        if started is False:  # 失败原因由播放窗口与 playback_error_classified 展示
            return False
        if hasattr(self.player_window, "set_cache_context"):
            active_url = str(pool[index].url or "").strip()
            active_hdrs = build_stream_headers(self.session_store, active_url, referer=referer)
            movie_id = _movie_id_of(item) or str(getattr(item, "key", "") or "")
            title_txt = str(getattr(item, "title", "") or getattr(item, "remarks", "") or movie_id or "影片").strip()
            self.player_window.set_cache_context(
                section_key=_SECTION_KEY,
                source_key=_SECTION_KEY,
                item_id=movie_id,
                title=title_txt,
                stream_url=active_url,
                headers=active_hdrs,
                cover_url=str(getattr(item, "poster_url", "") or "").strip(),
                is_preview=bool(is_preview),
                is_local=active_url.lower().startswith("file:"),
            )
        self.auth_panel.set_status_text(
            "正在播放预告片" if is_preview else "正在播放影片"
        )
        return True

    def _on_player_cache_requested(self) -> None:
        if self._closed:
            return
        ctx = self.player_window.cache_context() if hasattr(self.player_window, "cache_context") else None
        if not ctx:
            if hasattr(self.player_window, "set_cache_status_hint"):
                self.player_window.set_cache_status_hint("当前无可缓存的视频", level="info")
            return
        stream_url = str(ctx.get("stream_url") or "").strip()
        if bool(ctx.get("is_local")) or stream_url.lower().startswith("file:"):
            if hasattr(self.player_window, "set_cache_status_hint"):
                self.player_window.set_cache_status_hint("当前已是本地缓存文件", level="info")
            return
        if not stream_url:
            if hasattr(self.player_window, "set_cache_status_hint"):
                self.player_window.set_cache_status_hint("当前视频暂无可缓存地址", level="warn")
            return
        try:
            from ...core.db_cache_manager import shared_portal_cache_manager

            mgr = shared_portal_cache_manager()
            _task, outcome = mgr.enqueue_video(
                section_key=_SECTION_KEY,
                source_key=str(ctx.get("source_key") or _SECTION_KEY),
                item_id=str(ctx.get("item_id") or ""),
                title=str(ctx.get("title") or "影片"),
                stream_url=stream_url,
                headers=dict(ctx.get("headers") or {}),
                cover_url=str(ctx.get("cover_url") or ""),
                is_preview=bool(ctx.get("is_preview", False)),
            )
            if outcome == "already_cached":
                msg, lvl = "已缓存到本地", "ok"
                page = self._detail_page()
                if page is not None:
                    cid = str(ctx.get("item_id") or "").strip()
                    if cid and str(page.movie_id) == cid:
                        found = self._find_local_cached_video(cid)
                        if found is not None:
                            page.set_local_cache_path(found)
            elif outcome == "already_queued":
                msg, lvl = "已在缓存队列", "info"
            else:
                msg, lvl = "已加入本地缓存", "ok"
        except Exception as exc:  # noqa: BLE001
            _log_step("cache", "enqueue", False, type(exc).__name__)
            msg, lvl = f"缓存失败：{_clean_err(exc)}", "err"
        if hasattr(self.player_window, "set_cache_status_hint"):
            self.player_window.set_cache_status_hint(msg, level=lvl)
        self._notify(msg)

    def open_cached_item(self, source_key: str, item_id: str, output_path: str) -> bool:
        if self._closed:
            return False
        path_obj = Path(str(output_path or "").strip())
        if not path_obj.is_file():
            self._notify("本地缓存文件不存在或已移动", "warn")
            return False
        file_url = QUrl.fromLocalFile(str(path_obj.resolve())).toString()
        if not file_url:
            return False
        mid = str(item_id or path_obj.stem).strip()
        item = _item_for_movie_id(mid)
        cand = JavdbStreamCandidate(
            url=file_url,
            label="本地缓存",
            kind="full",
            mime="video/mp4",
            quality="本地",
            referer="",
        )
        started = self.player_window.play(
            item,
            (cand,),
            index=0,
            is_preview=False,
            headers_for=lambda _u: {},
        )
        if started is False:
            return False
        if hasattr(self.player_window, "set_cache_context"):
            self.player_window.set_cache_context(
                section_key=_SECTION_KEY,
                source_key=str(source_key or _SECTION_KEY),
                item_id=mid,
                title=item.title,
                stream_url=file_url,
                headers={},
                cover_url="",
                is_preview=False,
                is_local=True,
            )
        self.auth_panel.set_status_text("正在播放本地缓存")
        return True

    def _sync_player_context(self) -> None:
        """Give the player window the reviews / magnets / images of the film it plays."""
        item = self._current_detail.item if self._current_detail is not None else None
        if self._closed or item is None:
            return
        page = self._detail_page()
        if page is None or str(page.movie_id) != _movie_id_of(item):
            self.player_window.set_context(item)
            return
        self.player_window.set_context(item, **page.context_snapshot())

    def _on_player_resolve_requested(self, item) -> None:
        # 队列轮到某部：地址有时效，所以只存编号，此刻才解析
        self._resolve_and_play(item)

    def _on_player_status(self, text: str) -> None:
        if not self._closed and text:
            self.auth_panel.set_status_text(redact_portal_text(text))

    def _on_detail_enqueue_requested(self, _movie_id) -> None:
        item = getattr(self.surface, "_detail_item", None)
        if self._closed or item is None:
            return
        self.player_window.enqueue(item)
        self._notify("已加入播放队列")

    def _on_send_magnet_requested(self, uri: str) -> None:
        clean = str(uri or "").strip()
        if self._closed or not clean.startswith("magnet:?"):
            return
        engine = getattr(self._host_window, "host", None)
        admit = getattr(engine, "admit_text", None)
        if not callable(admit):
            self._notify("下载服务不可用，可复制磁力", "warn")
            return
        from ...core.bt_policy import bt_enabled

        if not bt_enabled():
            self._notify("内置 BT 下载未开启，可在设置开启或复制磁力到外部客户端", "warn")
            return
        if not self._confirm_send_magnet():
            return
        try:
            added, duplicate, errors = admit(clean)
        except Exception as exc:
            _log_step("magnet", "send", False, type(exc).__name__)
            self._notify("发送失败，可复制磁力", "err")
            return
        _log_step("magnet", "send", bool(added or duplicate), f"added={added} dup={duplicate} err={len(errors)}")
        if added:
            self._notify("已加入下载")
        elif duplicate:
            self._notify("此任务已在传输中", "warn")
        else:
            self._notify(redact_portal_text(str(errors[0])) if errors else "下载服务没有接受这条磁力", "err")

    def _confirm_send_magnet(self) -> bool:
        return studio_confirm(
            self.surface.window(),
            "发送到下载",
            "任务名称会显示在传输中，下载后也会出现在作品库。",
            subtitle="发送此磁力到传输？",
            ok_text="发送",
            cancel_text="取消",
        )

    def _request_web_html_snapshot(self) -> None:
        if self._closed or not self.web_bridge.is_available:
            return
        self._html_req_id += 1
        self.web_bridge.request_html(self._html_req_id)

    def _on_html_snapshot_ready(self, final_url: str, html_text: str, req_id: int) -> None:
        if self._closed or req_id != self._html_req_id:
            return
        url_obj = QUrl(str(final_url or ""))
        if _is_site_url(url_obj) and _VIDEO_PATH_RE.fullmatch(url_obj.path() or ""):
            base_item = _fallback_item_from_url(url_obj)
            detail = parse_detail_html(html_text, status_code=200, final_url=final_url, base_item=base_item)
            self._current_detail = detail
            self.cinema_stage.apply_detail_result(detail)
            self.auth_panel.set_status_text(redact_portal_text(detail.message or state_label(detail.state)))
            return

        gen = self.cinema_stage.next_request_generation()
        self._catalog_gen = gen
        result = parse_catalog_html(html_text, status_code=200, final_url=final_url or _HOME_URL)
        self._apply_catalog_outcome(result, page=1, generation=gen)

    # ------------------------------------------------------------------ Cinema stage catalog & detail
    def _on_category_selected(self, category_id: str) -> None:
        if self._closed:
            return
        self._cancel_detail_play()
        self._category_id = str(category_id or "home").strip() or "home"
        self._keyword = ""
        self._page = 1
        self._load_catalog(self._category_id, keyword="", page=1)

    def _on_search_submitted(self, keyword: str) -> None:
        if self._closed:
            return
        self._cancel_detail_play()
        self._keyword = str(keyword or "").strip()
        self._page = 1
        self._load_catalog(self._category_id, keyword=self._keyword, page=1)

    def _on_page_requested(self, page: int) -> None:
        if self._closed:
            return
        self._page = max(1, int(page or 1))
        self._load_catalog(self._category_id, keyword=self._keyword, page=self._page)

    # ------------------------------------------------------------------ Detail page (B5) actions
    def _on_detail_play_requested(self, movie_id) -> None:
        # 详情页 request_play → 既有 detail worker + player 流水线（首个可用播放源）
        self._play_movie_from_detail_page(str(movie_id or "").strip())

    def _play_movie_from_detail_page(self, movie_id: str) -> None:
        if self._closed:
            return
        shown = getattr(self.surface, "_detail_item", None)
        if movie_id:
            cached = self._find_local_cached_video(movie_id, shown)
            if cached is not None and self.open_cached_item(_SECTION_KEY, movie_id, str(cached)):
                page = self._detail_page()
                if page is not None and str(page.movie_id) == movie_id and not page.is_locally_cached:
                    page.set_local_cache_path(cached)
                return
        if not self._api_available() or not movie_id:
            _log_step("play", "request", False, "api client unavailable or empty movie id")
            self._notify("官方接口未就绪，请返回目录后重试", "err")
            return
        self._resolve_and_play(shown if _movie_id_of(shown) == movie_id else _item_for_movie_id(movie_id))

    def _resolve_and_play(self, item: CinemaItem) -> None:
        if self._closed or not self._api_available() or not _movie_id_of(item):
            return
        self._notify("正在解析播放源…")
        self._set_play_busy(True)
        self._detail_gen += 1
        gen = self._detail_gen
        prev, self._detail_worker = self._detail_worker, None
        self._release_worker(prev)
        worker = FnWorker(self._make_api_detail_work(item, gen), parent=None, abandon=True)
        self._detail_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, wk=worker: self._on_detail_play_done(g, wk, res, err),
            Qt.QueuedConnection,
        )
        worker.start()

    def _on_detail_play_done(self, gen: int, worker: FnWorker, res: object, err: object) -> None:
        if worker is self._detail_worker:
            self._detail_worker = None
        self._release_worker(worker)
        if self._closed or gen != self._detail_gen:
            return
        self._set_play_busy(False)
        if err or not isinstance(res, JavdbDetailResult):
            msg = _clean_err(err) or state_label(JavdbPageState.NETWORK_ERROR)
            _log_step("play", "resolve", False, msg)
            self._notify(f"播放源解析失败：{msg}", "err")
            return
        full = [c for c in res.streams if c.kind != "preview"]
        preview = [c for c in res.streams if c.kind == "preview"]
        safe_msg = redact_portal_text(res.message)
        _log_step(
            "play", "resolve", bool(full or preview),
            f"state={res.state.value} full={len(full)} preview={len(preview)} {safe_msg}",
        )
        if full:
            self._notify("")
            self._handoff_stream_to_player(full[0].url, False, captured_detail=res)
        elif preview:
            # 正片不可用时说明原因再播预告，不把预告冒充正片
            self._notify(safe_msg or "暂无在线正片，正在播放预告片", "warn")
            self._handoff_stream_to_player(preview[0].url, True, captured_detail=res)
            if safe_msg:
                self.auth_panel.set_status_text(f"{safe_msg} · 正在播放预告片")
        else:
            level = "err" if res.state == JavdbPageState.NETWORK_ERROR else "warn"
            self._notify(safe_msg or "暂无可用播放源", level)

    def _on_detail_preview_requested(self, url: str) -> None:
        # 详情页 request_preview → 既有预告片播放入口（_handoff_stream_to_player）
        if self._closed:
            return
        clean = str(url or "").strip()
        if not clean:
            self._notify("暂无可用预告片", "warn")
            return
        # 归属必须是当前详情页的影片，不能沿用上一部的 _current_detail
        item = getattr(self.surface, "_detail_item", None)
        base = (
            JavdbDetailResult(state=JavdbPageState.OK, item=item)
            if item is not None
            else self._current_detail
        )
        self._handoff_stream_to_player(clean, True, captured_detail=base)

    def _on_detail_review_action(self, movie_id, status: str) -> None:
        # B5 想看/看过：写入端点不在本版范围，如实说明没有保存（不伪造同步）
        if self._closed:
            return
        label = "想看" if str(status) == "want_watch" else "看过"
        self._notify(f"「{label}」标记尚未接入官方接口，本次没有保存", "warn")

    def _release_worker(self, worker: FnWorker | None) -> None:
        if worker is None:
            return
        try:
            worker.cancel()
        except Exception:
            pass
        disconnect_all(worker.done)
        release(worker)

    def _cancel_workers(self) -> None:
        self._catalog_deadline_timer.stop()
        self._catalog_pending_meta = None
        self._catalog_swr_key = None
        try:
            self._catalog_gen = self.cinema_stage.next_request_generation()
        except Exception:
            self._catalog_gen += 1
        self._detail_gen += 1
        self._html_req_id += 1
        cw, self._catalog_worker = self._catalog_worker, None
        dw, self._detail_worker = self._detail_worker, None
        lw, self._login_worker = self._login_worker, None
        sw, self._startup_worker = self._startup_worker, None
        self._release_worker(cw)
        self._release_worker(dw)
        self._release_worker(lw)
        self._release_worker(sw)
        if not self._closed:
            try:
                self.auth_panel.set_busy(False)
                self.cinema_stage.set_background_refreshing(False)
            except Exception:
                pass

    def _api_available(self) -> bool:
        if self._closed:
            return False
        if self.session_store.has_web_authenticated_session():
            hybrid = self.hybrid_client
            if hybrid is not None and not hybrid.is_closed():
                return True
        client = self.api_client
        return client is not None and not client.is_closed()

    def _load_catalog(
        self,
        category_id: str,
        *,
        keyword: str = "",
        page: int = 1,
        force_refresh: bool = False,
    ) -> None:
        if self._closed:
            return
        stage = self.cinema_stage
        gen = stage.next_request_generation()
        self._catalog_gen = gen
        self._catalog_deadline_timer.stop()
        self._catalog_pending_meta = None
        prev, self._catalog_worker = self._catalog_worker, None
        self._release_worker(prev)

        clean_cat = str(category_id or "home").strip() or "home"
        clean_kw = str(keyword or "").strip()
        page_num = max(1, int(page or 1))
        cache_key = self._catalog_cache_key(clean_cat, keyword=clean_kw, page=page_num)

        if force_refresh:
            with self._catalog_cache_lock:
                self._catalog_cache.pop(cache_key, None)
            cached = None
        else:
            cached = self._get_cached_catalog(cache_key)

        was_swr = cached is not None
        if was_swr:
            self._catalog_swr_key = cache_key
            self._displayed_catalog_key = cache_key
            stage.apply_catalog_result(cached, page=page_num, generation=gen)
            self.catalog_applied.emit(True)
            stage.set_background_refreshing(True, "正在后台刷新目录…")
        else:
            self._catalog_swr_key = None
            if self._displayed_catalog_key != cache_key and stage.grid_model.rowCount() > 0:
                stage.grid_model.set_items([])
                self._displayed_catalog_key = None
            stage.set_loading(True, "正在搜索…" if clean_kw else "正在加载目录…")

        timeout_s = max(0.05, float(self._catalog_timeout_s))
        if self._api_available():
            web_only = (
                not self.session_store.api_token()
                and self.session_store.has_web_authenticated_session()
            )
            self.auth_panel.set_busy(
                True,
                f"正在加载目录 · {_WEB_SESSION_LABEL}" if web_only else "正在加载目录 · 官方接口",
            )
            work = self._make_api_catalog_work(
                clean_cat, keyword=clean_kw, page=page_num, gen=gen, timeout_s=timeout_s
            )
        else:
            url = build_catalog_url(clean_cat, keyword=clean_kw, page=page_num)
            requested_auth = (not clean_kw) and (clean_cat in AUTH_REQUIRED_CATEGORIES)
            self.auth_panel.set_busy(True, "正在加载目录 · 官方网页")
            work = self._make_html_catalog_work(
                url, gen=gen, requested_auth=requested_auth, timeout_s=timeout_s
            )

        self._catalog_pending_meta = (gen, cache_key, page_num, was_swr)
        worker = FnWorker(work, parent=None, abandon=True)
        self._catalog_worker = worker
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, wk=worker, p=page_num, ck=cache_key, swr=was_swr: self._on_catalog_done(
                g, wk, res, err, p, cache_key=ck, was_swr=swr
            ),
            Qt.QueuedConnection,
        )
        self._catalog_deadline_timer.start(max(50, int(round(timeout_s * 1000.0))))
        worker.start()

    def _on_catalog_timeout(self) -> None:
        meta = self._catalog_pending_meta
        self._catalog_pending_meta = None
        if self._closed or meta is None:
            return
        gen, cache_key, page_num, was_swr = meta
        if gen != self._catalog_gen or not self.cinema_stage.is_current_generation(gen):
            return
        wk, self._catalog_worker = self._catalog_worker, None
        self._release_worker(wk)
        self._catalog_swr_key = None
        self.auth_panel.set_busy(False)
        self.cinema_stage.set_background_refreshing(False)
        _log_step("catalog", "timeout", False, f"budget={self._catalog_timeout_s:.2f}s swr={was_swr}")
        if was_swr and self._displayed_catalog_key == cache_key and self.cinema_stage.item_count() > 0:
            self.cinema_stage.set_loading(False)
            self.auth_panel.set_status_text("已显示缓存目录（刷新超时，可重试）")
            return
        self.cinema_stage.set_loading(False)
        self._displayed_catalog_key = None
        timeout_result = JavdbCatalogResult(
            state=JavdbPageState.NETWORK_ERROR,
            message="目录加载超时，请检查网络或代理后重试",
        )
        self._apply_catalog_outcome(timeout_result, page=page_num, generation=gen)

    def _make_html_catalog_work(
        self,
        url: str,
        *,
        gen: int,
        requested_auth: bool,
        timeout_s: float = _INTERACTIVE_CATALOG_TIMEOUT_S,
    ) -> Callable[[Callable[[], bool]], JavdbCatalogResult]:
        deadline = time.monotonic() + max(0.05, float(timeout_s))

        def _work(stop: Callable[[], bool]) -> JavdbCatalogResult:
            timed_out = [False]

            def _cancelled() -> bool:
                if self._closed or stop() or not self.cinema_stage.is_current_generation(gen):
                    return True
                if time.monotonic() >= deadline:
                    timed_out[0] = True
                    return True
                return False

            if _cancelled():
                msg = "目录加载超时，请检查网络或代理后重试" if timed_out[0] else "已取消"
                return JavdbCatalogResult(state=JavdbPageState.NETWORK_ERROR, message=msg)
            try:
                resp = self.transport.get_html(
                    url,
                    referer=_HOME_URL,
                    cancel_check=_cancelled,
                )
            except JavdbTransportError as exc:
                if timed_out[0]:
                    return JavdbCatalogResult(
                        state=JavdbPageState.NETWORK_ERROR,
                        message="目录加载超时，请检查网络或代理后重试",
                    )
                return JavdbCatalogResult(
                    state=exc.state,
                    message=redact_portal_text(str(exc)) or state_label(exc.state),
                )
            if _cancelled():
                msg = "目录加载超时，请检查网络或代理后重试" if timed_out[0] else "已取消"
                return JavdbCatalogResult(state=JavdbPageState.NETWORK_ERROR, message=msg)
            return parse_catalog_html(
                resp.text,
                status_code=resp.status_code,
                final_url=resp.final_url,
                requested_auth_page=requested_auth,
            )

        return _work

    def _make_api_catalog_work(
        self,
        category_id: str,
        *,
        keyword: str,
        page: int,
        gen: int,
        timeout_s: float = _INTERACTIVE_CATALOG_TIMEOUT_S,
    ) -> Callable[[Callable[[], bool]], JavdbCatalogResult]:
        client = self._data_client
        stage = self.cinema_stage
        token = self.session_store.api_token()
        web_auth = bool(self.session_store.has_web_authenticated_session())
        is_authed = bool(token) or web_auth
        if self.api_client is not None and hasattr(self.api_client, "set_token"):
            self.api_client.set_token(token)
        hint = self.session_store.account_hint
        web_label = self.session_store.web_user_label() if web_auth else ""
        effective_hint = (
            (hint or web_label or (_WEB_SESSION_LABEL if web_auth else ""))
            if is_authed
            else ""
        )
        clean_keyword = str(keyword or "").strip()
        deadline = time.monotonic() + max(0.05, float(timeout_s))

        def _work(stop: Callable[[], bool]) -> JavdbCatalogResult:
            timed_out = [False]

            def _cancelled() -> bool:
                if self._closed or stop() or not stage.is_current_generation(gen):
                    return True
                if time.monotonic() >= deadline:
                    timed_out[0] = True
                    return True
                return False

            try:
                if clean_keyword:
                    data = client.search(clean_keyword, page=page, cancel_check=_cancelled)
                elif category_id == "censored":
                    data = client.latest_movies(
                        type="0", filter_by="all", sort_by="update", page=page, cancel_check=_cancelled
                    )
                elif category_id == "uncensored":
                    data = client.latest_movies(
                        type="1", filter_by="all", sort_by="update", page=page, cancel_check=_cancelled
                    )
                elif category_id == "playable":
                    data = client.latest_movies(
                        type="all", filter_by="can_play", sort_by="update", page=page, cancel_check=_cancelled
                    )
                elif category_id == "rankings":
                    data = client.rankings(type="0", period="daily", cancel_check=_cancelled)
                elif category_id == "watched":
                    data = client.review_movies("watched", page=page, cancel_check=_cancelled)
                elif category_id == "want":
                    data = client.review_movies("want", page=page, cancel_check=_cancelled)
                else:
                    data = client.latest_movies(
                        type="all", filter_by="all", sort_by="update", page=page, cancel_check=_cancelled
                    )
            except JavdbApiError as exc:
                if timed_out[0]:
                    return JavdbCatalogResult(
                        state=JavdbPageState.NETWORK_ERROR,
                        message="目录加载超时，请检查网络或代理后重试",
                    )
                return JavdbCatalogResult(
                    state=exc.state,
                    message=redact_portal_text(exc.message) or state_label(exc.state),
                )
            if timed_out[0]:
                return JavdbCatalogResult(
                    state=JavdbPageState.NETWORK_ERROR,
                    message="目录加载超时，请检查网络或代理后重试",
                )
            result = records_to_catalog_result(
                data,
                authenticated=is_authed,
                account_hint=effective_hint,
            )
            if isinstance(data, Mapping) and data.get("source") == "web_html" and "has_next_page" in data:
                result = replace(result, has_next_page=bool(data["has_next_page"]))
            return result

        return _work

    def _on_catalog_done(
        self,
        gen: int,
        worker: FnWorker,
        res: object,
        err: object,
        page: int,
        *,
        cache_key: tuple[str, str, int, str] | None = None,
        was_swr: bool = False,
    ) -> None:
        if worker is self._catalog_worker:
            self._catalog_worker = None
            self._catalog_deadline_timer.stop()
            self._catalog_pending_meta = None
        self._release_worker(worker)
        if self._closed or gen != self._catalog_gen or not self.cinema_stage.is_current_generation(gen):
            return
        self._catalog_deadline_timer.stop()
        self._catalog_pending_meta = None
        self._catalog_swr_key = None
        self.auth_panel.set_busy(False)
        self.cinema_stage.set_background_refreshing(False)
        ok_result = not err and isinstance(res, JavdbCatalogResult)
        _log_step(
            "catalog", "done",
            ok_result and res.state == JavdbPageState.OK,
            f"state={res.state.value} items={len(res.items)} signed_in={res.authenticated}"
            if ok_result else _clean_err(err),
        )
        if err or not isinstance(res, JavdbCatalogResult):
            msg = _clean_err(err) or state_label(JavdbPageState.NETWORK_ERROR)
            result = JavdbCatalogResult(state=JavdbPageState.NETWORK_ERROR, message=msg)
        else:
            result = res

        if result.state == JavdbPageState.OK and result.items and cache_key is not None:
            self._put_cached_catalog(cache_key, result)
        elif result.state in (JavdbPageState.UNAUTHENTICATED, JavdbPageState.SESSION_EXPIRED):
            self._clear_catalog_cache()

        swr_keep_cached = (
            was_swr
            and cache_key is not None
            and self._displayed_catalog_key == cache_key
            and self.cinema_stage.item_count() > 0
        )
        if swr_keep_cached and result.state == JavdbPageState.NETWORK_ERROR:
            self.cinema_stage.set_loading(False)
            self.auth_panel.set_status_text("已显示缓存目录（后台刷新失败）")
            return

        if swr_keep_cached and result.state == JavdbPageState.OK and result.items:
            existing_keys = [it.key for it in self.cinema_stage._real_items()]
            incoming_keys = [it.key for it in result.items]
            if existing_keys == incoming_keys and bool(result.has_next_page) == bool(self.cinema_stage.has_next_page):
                self.cinema_stage.set_loading(False)
                if result.authenticated:
                    safe_hint = redact_portal_text(result.account_hint).strip()
                    if safe_hint:
                        self.session_store.set_account_hint(safe_hint)
                    self._set_auth_state_safe(True, safe_hint or self.session_store.account_hint)
                elif not result.authenticated:
                    status_text = redact_portal_text(result.message or state_label(result.state))
                    self.auth_panel.set_status_text(self._login_note or status_text)
                return

        self.cinema_stage.set_loading(False)
        self._displayed_catalog_key = (
            cache_key if (result.state == JavdbPageState.OK and result.items) else None
        )
        self._apply_catalog_outcome(result, page=page, generation=gen, preserve_scroll=swr_keep_cached)

    def _apply_catalog_outcome(
        self,
        result: JavdbCatalogResult,
        *,
        page: int,
        generation: int | None = None,
        preserve_scroll: bool = False,
    ) -> None:
        if not self.cinema_stage.apply_catalog_result(
            result, page=page, generation=generation, preserve_scroll=preserve_scroll
        ):
            return
        if result.authenticated:
            safe_hint = redact_portal_text(result.account_hint).strip()
            if safe_hint:
                self.session_store.set_account_hint(safe_hint)
            self._set_auth_state_safe(True, safe_hint or self.session_store.account_hint)
        elif result.state in (JavdbPageState.UNAUTHENTICATED, JavdbPageState.SESSION_EXPIRED):
            self._set_auth_state_safe(False, "")
        self.catalog_applied.emit(result.state == JavdbPageState.OK)
        status_text = redact_portal_text(result.message or state_label(result.state))
        if result.state != JavdbPageState.OK:
            self.auth_panel.set_access_state(result.state, status_text)
        elif not result.authenticated:
            self.auth_panel.set_status_text(self._login_note or status_text)

    def _make_api_detail_work(
        self,
        item: CinemaItem,
        gen: int,
    ) -> Callable[[Callable[[], bool]], JavdbDetailResult]:
        client = self._data_client
        store = self.session_store
        movie_id = _movie_id_of(item)

        def _work(stop: Callable[[], bool]) -> JavdbDetailResult:
            def _cancelled() -> bool:
                return self._closed or stop() or gen != self._detail_gen

            if not movie_id:
                return JavdbDetailResult(
                    state=JavdbPageState.NO_ONLINE_SOURCE,
                    item=item,
                    message=state_label(JavdbPageState.NO_ONLINE_SOURCE),
                )
            token = store.api_token()
            has_auth = bool(token) or bool(store.has_web_authenticated_session())
            data = self._get_cached_detail(movie_id)
            if data is None:
                try:
                    data = client.movie_detail(movie_id, cancel_check=_cancelled)
                except JavdbApiError as exc:
                    return JavdbDetailResult(
                        state=exc.state,
                        item=item,
                        message=redact_portal_text(exc.message) or state_label(exc.state),
                    )
                if not _cancelled():
                    self._cache_detail_payload(movie_id, data)

            _log_step("play", "detail_shape", True, describe_shape(data.get("movie", data)))
            previews = preview_candidates_from_detail(data)
            full_candidates: list[JavdbStreamCandidate] = []
            extra_message = ""
            if has_auth:
                vip_denied = False
                last_error = ""
                for source_id in extract_play_source_ids(data)[:4]:
                    if _cancelled():
                        break
                    try:
                        play_data = client.play(
                            movie_id, source_id=source_id, cancel_check=_cancelled
                        )
                    except JavdbApiError as exc:
                        _log_step(
                            "play", "source", False,
                            f"{exc.state.value} {exc.action} {redact_portal_text(exc.message)}",
                        )
                        if exc.state == JavdbPageState.PERMISSION_DENIED:
                            vip_denied = True
                            continue
                        if exc.state in (
                            JavdbPageState.UNAUTHENTICATED,
                            JavdbPageState.SESSION_EXPIRED,
                        ):
                            extra_message = (
                                redact_portal_text(exc.message) or state_label(exc.state)
                            )
                            break
                        if exc.state == JavdbPageState.NETWORK_ERROR:
                            last_error = redact_portal_text(exc.message)
                        continue
                    found = extract_play_candidates(play_data)
                    _log_step("play", "source", bool(found), describe_shape(play_data))
                    if found:
                        full_candidates.extend(found)
                        break
                if full_candidates:
                    extra_message = ""
                elif vip_denied and not extra_message:
                    extra_message = "此内容需要 VIP 权限才能在线播放"
                elif last_error and not extra_message:
                    extra_message = f"播放源请求失败：{last_error}"
            elif not previews:
                extra_message = "登录后可查看详情和在线播放"
            else:
                extra_message = "已加载官方预告片，登录后可在线播放"
            return detail_payload_to_detail_result(
                data,
                item,
                full_candidates=full_candidates,
                preview_candidates=previews,
                message=extra_message,
            )

        return _work

    # ------------------------------------------------------------------ Player host callbacks
    def _on_playback_verified(self, snapshot) -> None:
        if self._closed:
            return
        is_preview = bool(getattr(snapshot, "is_preview", False))
        _log_step(
            "play", "verified", True,
            f"preview={is_preview} duration_ms={getattr(snapshot, 'duration_ms', 0)}",
        )
        self.auth_panel.set_status_text(
            "正在播放预告片" if is_preview else "正在播放影片"
        )

    def _on_playback_error_classified(self, state_code: str, redacted_msg: str) -> None:
        if self._closed:
            return
        text = redact_portal_text(redacted_msg or state_label(state_code))
        _log_step("play", "player_error", False, f"{state_code} {text}")
        self.auth_panel.set_status_text(text)

    # ------------------------------------------------------------------ Deterministic teardown
    def shutdown(self, *_args) -> None:
        # J9：原逻辑保留（幂等、清 session）；J5 起由板块页生命周期承接调用
        if self._closed:
            return
        self._closed = True
        self._cancel_workers()
        self._auto_login_secret = None
        self._current_detail = None
        self._clear_detail_cache()
        self._clear_catalog_cache()
        forget_secrets()

        for step in (
            self.auth_panel.shutdown,
            self.player_window.shutdown,
            self.cinema_stage.shutdown,
            self.web_bridge.shutdown,
            self.transport.close,
            lambda: self.hybrid_client.close() if self.hybrid_client is not None else None,
            lambda: self.api_client.close() if self.api_client is not None else None,
            lambda: self.session_store.clear(remove_dpapi_file=False),
        ):
            try:
                step()
            except Exception as exc:
                _log_step("workspace", "shutdown_step", False, f"{type(exc).__name__}: {exc}")
