"""Unified Accounts, Cookies, Z-Library & Search Proxy Matrix Dialog."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re

from PySide6.QtCore import QEvent, QObject, Qt, SIGNAL, Signal
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ...core import cookies as CK, login_guard, settings as _settings
from ...core.automation_rules import PasswordVaultStore, _is_writable_path
from ...core.diagnostics import redact_basename
from ...core.models import PLATFORM_LABELS, Platform
from ...core.platform_groups import LOGIN_PROMPT_NETDISK_KEYS
from ...core.settings import LOGIN_PLATFORMS, CookieChoice
from ..login_dialog import LoginBrowser, confirm_logout, is_logged_in, logout, webengine_available
from ..qthreads import FnWorker, disconnect_all, release
from .theme import apply_windows_titlebar, studio_theme
from .widgets import (
    KpiMetricCard,
    PlatformAvatar,
    StatusBadge,
    StudioDialogHeader,
    _bind_theme_changed,
    apply_studio_chrome,
    style_dialog_buttons,
)

_URL_CREDS_RE = re.compile(r"(://)([^/\s@:]+:[^/\s@]+)(@)")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}(?:\.[A-Za-z0-9_-]*)?\b")
_AUTH_SCHEME_RE = re.compile(r"\b(Bearer|Basic)\s+([A-Za-z0-9_.~+/=-]{4,})", re.IGNORECASE)
_SECRET_KV_RE = re.compile(
    r"(?i)\b("
    r"cookies?|sessdata|bili_jct|bduss|sessionid(?:_ss)?|auth_token|ct0|web_session|"
    r"subp?|__pus|authortoken|access_token|refresh_token|token|password|passwd|pwd|"
    r"secret|api_?key|authorization"
    r")(\s*[:=]\s*)([^\s;,\]\)\"']+)"
)
_LONG_SECRET_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_./:-])[A-Za-z0-9_+/=-]{24,}(?![A-Za-z0-9_./:-])")
_PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
_EMAIL_RE = re.compile(r"^([^@\s]+)@([^@\s]+\.[^@\s]+)$")


def _mask_token_value(val: str) -> str:
    raw = str(val or "").strip()
    if not raw:
        return ""
    if len(raw) <= 6:
        return "****"
    return f"{raw[:2]}****{raw[-2:]}"


def mask_credential_summary(text: str) -> str:
    """Redact plaintext cookies, bearer/JWT tokens, passwords and URL secrets from any UI summary."""
    raw = str(text or "")
    if not raw:
        return ""
    out = _URL_CREDS_RE.sub(r"\1****\3", raw)
    out = _JWT_RE.sub("eyJ****", out)
    out = _AUTH_SCHEME_RE.sub(lambda m: f"{m.group(1)} ****", out)
    out = _SECRET_KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_mask_token_value(m.group(3))}", out)

    def _mask_long(m: re.Match[str]) -> str:
        tok = m.group(0)
        has_alpha = any(ch.isalpha() for ch in tok)
        has_digit = any(ch.isdigit() for ch in tok)
        if has_alpha and has_digit:
            return _mask_token_value(tok)
        return tok

    return _LONG_SECRET_TOKEN_RE.sub(_mask_long, out)


def mask_account_identity(text: str) -> str:
    """Format an account identifier safely for UI display without echoing raw credentials."""
    clean = mask_credential_summary(str(text or "").strip())
    if not clean or clean == "（未确认）":
        return clean
    if _PHONE_RE.fullmatch(clean):
        return f"{clean[:3]}****{clean[-4:]}"
    em = _EMAIL_RE.fullmatch(clean)
    if em:
        local, dom = em.group(1), em.group(2)
        prefix = local[:2] if len(local) >= 4 else local[:1]
        return f"{prefix}***@{dom}"
    if " " not in clean and len(clean) >= 12 and re.fullmatch(r"[A-Za-z0-9_.-]+", clean):
        return _mask_token_value(clean)
    return clean


def _sanitize_cookie_tooltip(detail_text: str) -> str:
    lines: list[str] = []
    for raw_line in str(detail_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("文件："):
            base = redact_basename(line[len("文件："):].strip())
            line = f"文件：{base}" if base else "文件：已配置"
        lines.append(mask_credential_summary(line))
    return "\n".join(lines)


def _luminance(c: QColor) -> float:
    def _ch(v: int) -> float:
        x = v / 255.0
        return x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4

    return 0.2126 * _ch(c.red()) + 0.7152 * _ch(c.green()) + 0.0722 * _ch(c.blue())


def _contrast_ratio(fg: QColor, bg: QColor) -> float:
    l1, l2 = _luminance(fg), _luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _ensure_min_contrast(fg_hex: str, bg_hex: str, *, minimum: float = 4.5) -> str:
    fg = QColor(fg_hex)
    bg = QColor(bg_hex)
    if _contrast_ratio(fg, bg) >= minimum:
        return fg.name()
    bg_dark = _luminance(bg) < 0.35
    cur = QColor(fg)
    for _ in range(10):
        cur = cur.lighter(115) if bg_dark else cur.darker(115)
        if _contrast_ratio(cur, bg) >= minimum:
            return cur.name()
    return studio_theme.token("text")


def _probe_dpapi_account_store(path: Path, *, kind: str) -> tuple[str, str]:
    """Passively verify a DPAPI account .bin file is readable/decryptable without modifying disk."""
    if not os.path.lexists(path):
        return ("ok", "")
    read_only = not _is_writable_path(path)
    try:
        raw = path.read_bytes()
        if not raw:
            return ("read_only", "只读") if read_only else ("ok", "")
        if len(raw) > 256 * 1024:
            return ("decrypt_failed", "凭据文件超出安全大小上限")
        if kind == "cnhifi":
            from ...core.cnhifi_account import _CnhifiSecrets

            plain = _CnhifiSecrets().unprotect(raw.decode("ascii")).decode("utf-8")
        else:
            from ...core.zlib_account import _ZlibSecrets

            plain = _ZlibSecrets().unprotect(raw.decode("ascii")).decode("utf-8")
        data = json.loads(plain)
        if not isinstance(data, dict):
            return ("decrypt_failed", "凭据结构无效")
    except Exception:
        return ("decrypt_failed", "解密校验失败")
    if read_only:
        return ("read_only", "只读")
    return ("ok", "")


class _DirtyClosePromptDialog(QDialog):
    """Explicit 3-way Save / Discard / Continue Editing prompt for dirty dialogs."""

    def __init__(self, parent: QWidget | None, *, title: str, message: str):
        super().__init__(parent)
        self.setObjectName("ogStudioModal")
        self.setWindowTitle(title)
        self.setMinimumWidth(440)
        self.choice: str = "cancel"

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)

        self._header = StudioDialogHeader(title, "未保存的修改不会自动丢弃", self)
        self._header.add_action(StatusBadge("待确认", "warn", self._header))
        lay.addWidget(self._header)

        self._msg_lbl = QLabel(message, self)
        self._msg_lbl.setTextFormat(Qt.PlainText)
        self._msg_lbl.setWordWrap(True)
        self._msg_lbl.setProperty("role", "body")
        lay.addWidget(self._msg_lbl)

        row = QHBoxLayout()
        row.setContentsMargins(0, 6, 0, 0)
        row.setSpacing(8)
        self.discard_btn = QPushButton("放弃更改", self)
        self.discard_btn.clicked.connect(lambda: self._finish("discard"))
        self.cancel_btn = QPushButton("继续编辑", self)
        self.cancel_btn.clicked.connect(lambda: self._finish("cancel"))
        self.save_btn = QPushButton("保存并关闭", self)
        self.save_btn.setDefault(True)
        self.save_btn.clicked.connect(lambda: self._finish("save"))
        style_dialog_buttons(primary=(self.save_btn,), danger=(self.discard_btn,), ghost=(self.cancel_btn,))
        row.addWidget(self.discard_btn)
        row.addStretch(1)
        row.addWidget(self.cancel_btn)
        row.addWidget(self.save_btn)
        lay.addLayout(row)

        QWidget.setTabOrder(self.discard_btn, self.cancel_btn)
        QWidget.setTabOrder(self.cancel_btn, self.save_btn)

        apply_studio_chrome(self, animate=False)
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def _finish(self, choice: str) -> None:
        self.choice = choice
        if choice == "cancel":
            self.reject()
        else:
            self.accept()

    def apply_theme(self, *_args) -> None:
        apply_windows_titlebar(self)
        t = studio_theme.token
        err_fg = _ensure_min_contrast(t("err"), t("err_bg"))
        self.setStyleSheet(
            f"""
            QDialog#ogStudioModal {{ background: {t('bg')}; color: {t('text')}; }}
            QPushButton[tier="danger"] {{ background: {t('err_bg')}; color: {err_fg}; border: 1px solid {err_fg}; }}
            """
        )
        self.update()


class AccountsDialog(QDialog):
    """Clean single-matrix dialog uniting LoginManager, CookieStatus, Z-Library, and Clash Proxy."""

    credentials_changed = Signal()

    def __init__(self, host_obj, parent: QWidget | None = None, *, focus_platform: str = ""):
        super().__init__(parent)
        self.setObjectName("ogStudioModal")
        self.setWindowTitle("账号与会员中心")
        self.resize(940, 620)
        self.setMinimumSize(720, 520)
        self._host = host_obj
        self._focus_platform = focus_platform
        self._closed = False
        self._force_closing = False
        self._check_workers: list = []
        self._committed_cookies: dict = copy.deepcopy(dict(getattr(self._host.s, "cookies", None) or {}))
        self._draft_cookies: dict | None = None
        self._last_save_error: str = ""
        self._ro_platforms: set[str] = set()
        self._card_focus_widgets: list[QWidget] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)

        self._header = StudioDialogHeader(
            "账号与会员中心",
            "管理各平台登录凭据与会员状态",
            self,
        )
        self._header_buttons: list[QPushButton] = []
        if self._focus_platform == "cnhifi":
            self.cnhifi_quick_btn = QPushButton("登录 CNHiFi 会员…", self)
            self.cnhifi_quick_btn.setProperty("tier", "primary")
            self.cnhifi_quick_btn.setCursor(Qt.PointingHandCursor)
            self.cnhifi_quick_btn.clicked.connect(self._open_cnhifi_login)
            self._header.add_action(self.cnhifi_quick_btn)
            self._header_buttons.append(self.cnhifi_quick_btn)

        self.ext_members_btn = QPushButton("扩展会员", self)
        self.ext_members_btn.setProperty("pill", True)
        self.ext_members_btn.setCursor(Qt.PointingHandCursor)
        self.ext_members_btn.setToolTip("管理独立站点会员凭据")
        ext_menu = QMenu(self.ext_members_btn)
        ext_menu.addAction("CNHiFi Hi-Res 会员…", self._open_cnhifi_login)
        ext_menu.addAction("Z-Library 书库账号…", self._open_zlib_login)
        self.ext_members_btn.setMenu(ext_menu)
        self._header.add_action(self.ext_members_btn)
        self._header_buttons.append(self.ext_members_btn)
        root.addWidget(self._header)

        # Graceful degradation & recovery guidance banner (shown on read-only or decryption failures)
        self._recovery_banner = QFrame(self)
        self._recovery_banner.setObjectName("accountsRecoveryBanner")
        rb_lay = QHBoxLayout(self._recovery_banner)
        rb_lay.setContentsMargins(12, 8, 12, 8)
        rb_lay.setSpacing(10)
        self._recovery_badge = StatusBadge("需处理", "warn", self._recovery_banner)
        rb_lay.addWidget(self._recovery_badge, 0, Qt.AlignTop)
        self._recovery_lbl = QLabel("", self._recovery_banner)
        self._recovery_lbl.setTextFormat(Qt.PlainText)
        self._recovery_lbl.setWordWrap(True)
        rb_lay.addWidget(self._recovery_lbl, 1)
        self._recovery_retry_btn = QPushButton("重新检测", self._recovery_banner)
        self._recovery_retry_btn.setProperty("pill", True)
        self._recovery_retry_btn.setCursor(Qt.PointingHandCursor)
        self._recovery_retry_btn.setToolTip("重新检测凭据状态")
        self._recovery_retry_btn.clicked.connect(self.refresh)
        rb_lay.addWidget(self._recovery_retry_btn, 0, Qt.AlignVCenter)
        self._recovery_banner.hide()
        root.addWidget(self._recovery_banner)

        # Unsaved draft notification bar
        self._dirty_bar = QFrame(self)
        self._dirty_bar.setObjectName("studioDirtyBar")
        db_lay = QHBoxLayout(self._dirty_bar)
        db_lay.setContentsMargins(12, 8, 12, 8)
        db_lay.setSpacing(8)
        self._dirty_lbl = QLabel("有未保存的 Cookie 来源修改，保存后才会应用到下载任务。", self._dirty_bar)
        self._dirty_lbl.setTextFormat(Qt.PlainText)
        self._dirty_lbl.setWordWrap(True)
        db_lay.addWidget(self._dirty_lbl, 1)
        self._discard_draft_btn = QPushButton("放弃更改", self._dirty_bar)
        self._discard_draft_btn.setProperty("tier", "danger")
        self._discard_draft_btn.setCursor(Qt.PointingHandCursor)
        self._discard_draft_btn.setToolTip("放弃未保存修改")
        self._discard_draft_btn.clicked.connect(self.discard_changes)
        self._save_draft_btn = QPushButton("保存更改", self._dirty_bar)
        self._save_draft_btn.setProperty("tier", "primary")
        self._save_draft_btn.setCursor(Qt.PointingHandCursor)
        self._save_draft_btn.setToolTip("保存当前修改")
        self._save_draft_btn.clicked.connect(self.save_changes)
        db_lay.addWidget(self._discard_draft_btn)
        db_lay.addWidget(self._save_draft_btn)
        self._dirty_bar.hide()
        root.addWidget(self._dirty_bar)

        # Health Summary KPI Row
        kpi_row = QHBoxLayout()
        kpi_row.setContentsMargins(0, 0, 0, 0)
        kpi_row.setSpacing(10)
        self._kpi_logged = KpiMetricCard("已登录凭据", "0", f"共 {len(LOGIN_PLATFORMS)} 个平台", role="ok", parent=self)
        self._kpi_held = KpiMetricCard("待处理验证", "0", "风控或滑块验证", role="warn", parent=self)
        self._kpi_pending = KpiMetricCard("未配置账号", "0", "按需点击卡片登录", role="text", parent=self)
        for card in (self._kpi_logged, self._kpi_held, self._kpi_pending):
            card.label_lbl.setProperty("role", "muted")
            kl = card.layout()
            if kl is not None:
                kl.setContentsMargins(12, 6, 12, 6)
                kl.setSpacing(1)
            card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
            kpi_row.addWidget(card, 1)
        root.addLayout(kpi_row)

        scroll = QScrollArea(self)
        scroll.setObjectName("accountsScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFocusPolicy(Qt.NoFocus)
        scroll.viewport().setObjectName("accountsScrollViewport")
        self._scroll = scroll
        self._grid_host = QWidget()
        self._grid_host.setObjectName("accountsGridHost")
        self._sections_lay = QVBoxLayout(self._grid_host)
        self._sections_lay.setContentsMargins(2, 2, 6, 4)
        self._sections_lay.setSpacing(12)
        self._card_grids: list[QGridLayout] = []
        self._platform_cards: dict[str, QFrame] = {}
        self._grid = self
        scroll.setWidget(self._grid_host)
        root.addWidget(scroll, 1)

        foot = QHBoxLayout()
        self._status_lbl = QLabel("", self)
        self._status_lbl.setTextFormat(Qt.PlainText)
        self._status_lbl.setProperty("role", "muted")
        foot.addWidget(self._status_lbl, 1)
        self._close_btn = QPushButton("完成", self)
        self._close_btn.setProperty("tier", "primary")
        self._close_btn.setMinimumWidth(88)
        self._close_btn.setCursor(Qt.PointingHandCursor)
        self._close_btn.clicked.connect(self._on_done_clicked)
        foot.addWidget(self._close_btn)
        root.addLayout(foot)

        apply_studio_chrome(self, animate=True)
        _bind_theme_changed(self, "apply_theme")
        self.refresh()
        self.apply_theme()

    # ------------------------------------------------------------------ theme
    def apply_theme(self, *_args) -> None:
        if self._closed:
            return
        apply_windows_titlebar(self)
        t = studio_theme.token
        bg = t("bg")
        surf = t("surface")
        card = t("card")
        card2 = t("card2")
        inp = t("input")
        txt = t("text")
        muted = t("muted")
        border = t("qss_border")
        border_strong = t("qss_border_strong")
        accent = t("accent")
        err_bg = t("err_bg")
        warn_bg = t("warn_bg")
        err_fg = _ensure_min_contrast(t("err"), err_bg)
        warn_border = _ensure_min_contrast(t("warn"), bg)
        err_border = _ensure_min_contrast(t("err"), bg)
        banner_bg = err_bg if self._recovery_badge._role == "err" else warn_bg
        banner_border = err_border if self._recovery_badge._role == "err" else warn_border

        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(bg))
        pal.setColor(QPalette.WindowText, QColor(txt))
        pal.setColor(QPalette.Base, QColor(card))
        pal.setColor(QPalette.Text, QColor(txt))
        self.setPalette(pal)

        self.setStyleSheet(
            f"""
            QDialog#ogStudioModal {{
                background: {bg};
                color: {txt};
            }}
            QWidget#accountsScrollViewport, QWidget#accountsGridHost {{
                background: {bg};
                color: {txt};
            }}
            QFrame#studioKpiCard {{
                background: {surf};
                border: 1px solid {border};
                border-radius: 12px;
            }}
            QFrame#studioKpiCard QLabel[role="subtle"], QFrame#studioKpiCard QLabel[role="muted"] {{
                color: {muted};
            }}
            QFrame#accountsRecoveryBanner {{
                background: {banner_bg};
                border: 1px solid {banner_border};
                border-radius: 10px;
            }}
            QFrame#accountsRecoveryBanner QLabel {{
                color: {txt};
            }}
            QFrame#studioDirtyBar {{
                background: {card2};
                border: 1px solid {accent};
                border-radius: 10px;
            }}
            QFrame#studioDirtyBar QLabel {{
                color: {txt};
            }}
            QFrame[card="true"] {{
                background: {card};
                border: 1px solid {border};
                border-radius: 12px;
            }}
            QFrame[card="true"][focusActive="true"] {{
                border: 1.5px solid {accent};
            }}
            QFrame[card="true"] QLabel[role="muted"] {{
                color: {muted};
            }}
            QComboBox {{
                background: {inp};
                color: {txt};
                border: 1px solid {border_strong};
            }}
            QPushButton[tier="danger"] {{
                background: {err_bg};
                color: {err_fg};
                border: 1px solid {err_fg};
            }}
            """
        )

        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        for kpi in (self._kpi_logged, self._kpi_held, self._kpi_pending):
            kpi._restyle()
            kpi.update()
        for child in self.findChildren(PlatformAvatar):
            child.update()
        for badge in self.findChildren(StatusBadge):
            badge._apply()
        self._scroll.viewport().update()
        self.update()

    # ------------------------------------------------------------------ dirty & close
    def is_dirty(self) -> bool:
        return self._draft_cookies is not None

    def _effective_cookie_choice(self, p: str) -> CookieChoice:
        source_map = self._draft_cookies if self._draft_cookies is not None else self._committed_cookies
        raw = source_map.get(p) if isinstance(source_map, dict) else None
        if isinstance(raw, dict):
            return CookieChoice(
                mode=str(raw.get("mode") or "auto"),
                file=str(raw.get("file") or ""),
                browser=str(raw.get("browser") or "firefox"),
            )
        return self._host.s.cookie_choice(p)

    def _sync_dirty_bar(self) -> None:
        dirty = self.is_dirty()
        self._dirty_bar.setVisible(dirty)
        if dirty:
            self._dirty_lbl.setText("存在未保存的 Cookie 来源更改，点击「保存更改」生效，或放弃草稿。")
        self._sync_tab_order()

    def save_changes(self) -> bool:
        if not self.is_dirty():
            return True
        prev_cookies = copy.deepcopy(dict(getattr(self._host.s, "cookies", None) or {}))
        candidate = copy.deepcopy(self._draft_cookies)
        try:
            self._host.s.cookies = candidate
            self._host.s.save()
        except OSError as exc:
            # Never leave a failed-to-save draft active in runtime memory.
            self._host.s.cookies = prev_cookies
            reason = mask_credential_summary(str(exc) or "文件不可写")
            self._last_save_error = (
                f"无法保存设置（{reason}）；修改已保留为未提交草稿且未写入运行配置。"
                "请取消只读属性或关闭占用程序后重试保存，或点击「放弃更改」。"
            )
            self._status_lbl.setText(mask_credential_summary(f"保存失败：{reason}"))
            self._sync_recovery_banner(self._probe_storage_health())
            self._sync_dirty_bar()
            return False

        self._committed_cookies = copy.deepcopy(dict(getattr(self._host.s, "cookies", None) or {}))
        self._draft_cookies = None
        self._last_save_error = ""
        try:
            self._host.refresh_queued_specs()
        except Exception:
            pass
        self.credentials_changed.emit()
        self._sync_dirty_bar()
        self.refresh()
        self._status_lbl.setText("已保存账号与 Cookie 来源设置")
        return True

    def discard_changes(self) -> None:
        self._draft_cookies = None
        self._last_save_error = ""
        self._host.s.cookies = copy.deepcopy(self._committed_cookies)
        self._sync_dirty_bar()
        self.refresh()
        self._status_lbl.setText("已放弃未保存的更改")

    def _prompt_dirty_action(self) -> str:
        dlg = _DirtyClosePromptDialog(
            self,
            title="保存账号设置更改？",
            message="你有尚未保存的 Cookie 来源更改。请选择保存后关闭、放弃草稿，或留在此窗口继续编辑。",
        )
        try:
            dlg.exec()
            return dlg.choice
        finally:
            dlg.deleteLater()

    def _confirm_and_handle_dirty(self) -> bool:
        if not self.is_dirty():
            return True
        choice = self._prompt_dirty_action()
        if choice == "save":
            return self.save_changes()
        if choice == "discard":
            self.discard_changes()
            return True
        return False

    def _on_done_clicked(self) -> None:
        if self.is_dirty():
            if not self.save_changes():
                return
        self._force_closing = True
        try:
            self.accept()
        finally:
            self._force_closing = False

    def _request_close(self) -> None:
        if self.is_dirty():
            if not self._confirm_and_handle_dirty():
                return
        self._force_closing = True
        try:
            super().reject()
        finally:
            self._force_closing = False

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key_Escape:
            event.accept()
            self._request_close()
            return
        super().keyPressEvent(event)

    def reject(self) -> None:  # noqa: N802
        if not self._force_closing and self.is_dirty():
            self._request_close()
            return
        super().reject()

    # ------------------------------------------------------------------ health & recovery
    def _probe_storage_health(self) -> list[tuple[str, str]]:
        issues: list[tuple[str, str]] = []
        self._ro_platforms = set()
        base = _settings.app_dir()

        if getattr(self._host.s, "read_only", False):
            issues.append(("warn", "设置文件处于只读或锁定状态；请释放占用或取消只读属性后重试保存。"))
        else:
            settings_path = base / "settings.json"
            if os.path.lexists(settings_path) and not _is_writable_path(settings_path):
                issues.append(("warn", "设置文件（settings.json）为只读，无法持久化更改；请取消只读属性后重试。"))

        try:
            v_state, v_msg = PasswordVaultStore(base).probe_health()
            if v_state == "decrypt_failed":
                issues.append(("err", v_msg))
            elif v_state == "read_only":
                issues.append(("warn", v_msg))
        except Exception:
            issues.append(("err", "解压密码库校验异常；原始文件已保留，请检查权限或备份后重新配置。"))

        for fname, label, kind in (
            ("cnhifi_account.bin", "CNHiFi 会员", "cnhifi"),
            ("zlib_account.bin", "Z-Library", "zlib"),
        ):
            st, _ = _probe_dpapi_account_store(base / fname, kind=kind)
            if st == "decrypt_failed":
                issues.append(
                    (
                        "err",
                        f"{label} 凭据解密校验失败（可能为跨 Windows 用户迁移或文件损坏）；"
                        "原文件已保留，请点击「扩展会员」重新登录以重建。",
                    )
                )
            elif st == "read_only":
                issues.append(
                    ("warn", f"{label} 凭据文件（{fname}）为只读；请取消只读属性后再更新或退出账号。")
                )

        cdir = _settings.cookies_dir()
        if os.path.lexists(cdir) and not _is_writable_path(cdir):
            issues.append(("warn", "Cookie 目录处于只读状态，无法保存新的登录会话；请检查目录写入权限。"))

        ro_labels: list[str] = []
        bad_meta_labels: list[str] = []
        for p in LOGIN_PLATFORMS:
            label = PLATFORM_LABELS[Platform(p)]
            choice = self._effective_cookie_choice(p)
            cpath = Path(choice.file) if (choice.mode == "file" and choice.file.strip()) else _settings.login_cookie_file(p)
            if os.path.lexists(cpath) and not _is_writable_path(cpath):
                self._ro_platforms.add(p)
                ro_labels.append(label)
            mpath = CK.login_meta_file(p)
            if os.path.lexists(mpath):
                if not _is_writable_path(mpath):
                    self._ro_platforms.add(p)
                    if label not in ro_labels:
                        ro_labels.append(label)
                try:
                    raw_meta = json.loads(mpath.read_text("utf-8-sig"))
                    if not isinstance(raw_meta, dict):
                        bad_meta_labels.append(label)
                except (OSError, ValueError):
                    bad_meta_labels.append(label)

        if ro_labels:
            shown = "、".join(ro_labels[:4]) + ("等" if len(ro_labels) > 4 else "")
            issues.append(("warn", f"{shown} 的 Cookie 文件为只读，无法覆盖更新；请取消文件只读属性后重试。"))
        if bad_meta_labels:
            shown = "、".join(bad_meta_labels[:4]) + ("等" if len(bad_meta_labels) > 4 else "")
            issues.append(("err", f"{shown} 的登录元数据无法解析；原文件已保留，请重新登录以恢复会话状态。"))

        return issues

    def _sync_recovery_banner(self, issues: list[tuple[str, str]]) -> None:
        lines: list[str] = []
        has_err = False
        if self._last_save_error:
            has_err = True
            lines.append(mask_credential_summary(self._last_save_error))
        for sev, msg in issues:
            if sev == "err":
                has_err = True
            lines.append(mask_credential_summary(msg))
        if not lines:
            self._recovery_banner.hide()
            return
        self._recovery_badge.set_badge("解密/写入异常" if has_err else "只读提示", "err" if has_err else "warn")
        self._recovery_lbl.setText("\n".join(lines))
        self._recovery_banner.show()
        self.apply_theme()

    # ------------------------------------------------------------------ lifecycle & layout
    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        apply_windows_titlebar(self)
        focus_card = self._platform_cards.get(self._focus_platform)
        if focus_card is not None:
            self._scroll.ensureWidgetVisible(focus_card)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if event.type() == QEvent.FocusIn and isinstance(watched, QWidget):
            if self._grid_host.isAncestorOf(watched):
                self._scroll.ensureWidgetVisible(watched, 12, 16)
        return super().eventFilter(watched, event)

    def count(self) -> int:
        return sum(g.count() for g in self._card_grids)

    def _sync_tab_order(self) -> None:
        order: list[QWidget] = []
        for btn in self._header_buttons:
            if not btn.isHidden():
                order.append(btn)
        if not self._recovery_banner.isHidden():
            order.append(self._recovery_retry_btn)
        if not self._dirty_bar.isHidden():
            order.append(self._save_draft_btn)
            order.append(self._discard_draft_btn)
        for w in self._card_focus_widgets:
            order.append(w)
        order.append(self._close_btn)
        for a, b in zip(order, order[1:]):
            QWidget.setTabOrder(a, b)

    def refresh(self) -> None:
        if not self.is_dirty():
            self._committed_cookies = copy.deepcopy(dict(getattr(self._host.s, "cookies", None) or {}))

        issues = self._probe_storage_health()
        self._card_grids.clear()
        self._platform_cards.clear()
        self._card_focus_widgets.clear()
        while self._sections_lay.count():
            item = self._sections_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        netdisk_keys = [p for p in LOGIN_PLATFORMS if p in LOGIN_PROMPT_NETDISK_KEYS]
        social_keys = [p for p in LOGIN_PLATFORMS if p not in netdisk_keys]

        logged_n = 0
        held_n = 0
        for p in LOGIN_PLATFORMS:
            try:
                if is_logged_in(p):
                    logged_n += 1
            except Exception:
                pass
            try:
                if login_guard.held(p):
                    held_n += 1
            except Exception:
                pass
        self._kpi_logged.set_value(f"{logged_n} / {len(LOGIN_PLATFORMS)}")
        self._kpi_held.set_value(str(held_n))
        self._kpi_pending.set_value(str(max(0, len(LOGIN_PLATFORMS) - logged_n)))

        for section_title, group in (("登录网盘通道", netdisk_keys), ("社交与内容平台", social_keys)):
            if not group:
                continue
            sec_wrap = QWidget(self._grid_host)
            sec_lay = QVBoxLayout(sec_wrap)
            sec_lay.setContentsMargins(0, 0, 0, 0)
            sec_lay.setSpacing(8)
            sec_lbl = QLabel(f"{section_title} ({len(group)})", sec_wrap)
            sec_lbl.setProperty("role", "section")
            sec_lay.addWidget(sec_lbl)
            grid = QGridLayout()
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setSpacing(10)
            for idx, p in enumerate(group):
                card = self._build_platform_card(p)
                self._platform_cards[p] = card
                grid.addWidget(card, idx // 2, idx % 2)
                card.show()
            sec_lay.addLayout(grid)
            self._card_grids.append(grid)
            self._sections_lay.addWidget(sec_wrap)
        self._sections_lay.addStretch(1)

        self._sync_recovery_banner(issues)
        self._sync_dirty_bar()
        self._sync_tab_order()

    def _build_platform_card(self, p: str) -> QFrame:
        card = QFrame(self._grid_host)
        card.setProperty("card", True)
        if p == self._focus_platform:
            card.setProperty("focusActive", True)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        label = PLATFORM_LABELS[Platform(p)]
        try:
            logged = bool(is_logged_in(p))
        except Exception:
            logged = False
        try:
            hold = login_guard.held(p)
        except Exception:
            hold = None
        choice = self._effective_cookie_choice(p)
        try:
            raw_acc = CK.account_text(p) if logged else ""
        except Exception:
            raw_acc = ""
        acc = mask_account_identity(raw_acc)

        top = QHBoxLayout()
        top.setSpacing(10)
        top.addWidget(PlatformAvatar(p, label[:2], card, size=34))
        info = QVBoxLayout()
        info.setSpacing(1)
        name_row = QHBoxLayout()
        name_row.setSpacing(6)
        name_lbl = QLabel(label, card)
        name_lbl.setTextFormat(Qt.PlainText)
        nf = QFont(name_lbl.font())
        nf.setWeight(QFont.Weight.DemiBold)
        name_lbl.setFont(nf)
        name_row.addWidget(name_lbl)
        if p in self._ro_platforms:
            name_row.addWidget(StatusBadge("只读", "warn", card))
        elif hold:
            name_row.addWidget(StatusBadge("需验证", "warn", card))
        elif logged:
            name_row.addWidget(StatusBadge("已登录", "ok", card))
        else:
            name_row.addWidget(StatusBadge("未登录", "muted", card))
        name_row.addStretch(1)
        info.addLayout(name_row)

        try:
            ck_st = CK.cookie_status(p, self._host.s)
            detail_summary = mask_credential_summary(f"{ck_st.source_text} · {ck_st.state_text}")
            tip_text = _sanitize_cookie_tooltip(ck_st.detail())
        except Exception:
            detail_summary = "凭据状态读取失败，请检查文件权限"
            tip_text = "无法读取本地凭据"

        det_lbl = QLabel(str(acc or detail_summary), card)
        det_lbl.setTextFormat(Qt.PlainText)
        det_lbl.setProperty("role", "muted")
        if tip_text:
            det_lbl.setToolTip(tip_text)
        info.addWidget(det_lbl)
        top.addLayout(info, 1)
        lay.addLayout(top)

        bottom = QHBoxLayout()
        bottom.setSpacing(6)
        mode_combo = QComboBox(card)
        mode_combo.setAccessibleName(f"{label} Cookie 来源")
        for m, txt in (("auto", "自动"), ("browser", "读取系统浏览器"), ("file", "cookies.txt"), ("none", "不使用")):
            mode_combo.addItem(txt, m)
        ci = mode_combo.findData(choice.mode)
        if ci >= 0:
            mode_combo.setCurrentIndex(ci)
        mode_combo.currentIndexChanged.connect(
            lambda _i, pp=p, cb=mode_combo: self._change_cookie_mode(pp, str(cb.currentData() or "auto"))
        )
        mode_combo.installEventFilter(self)
        bottom.addWidget(mode_combo, 1)
        self._card_focus_widgets.append(mode_combo)

        if hold:
            v_btn = QPushButton("处理验证", card)
            v_btn.setProperty("tier", "primary")
            v_btn.setCursor(Qt.PointingHandCursor)
            v_btn.clicked.connect(lambda _c=False, pp=p: self._login(pp, verify=True))
            v_btn.installEventFilter(self)
            bottom.addWidget(v_btn)
            self._card_focus_widgets.append(v_btn)

        if logged:
            out_btn = QPushButton("退出", card)
            out_btn.setProperty("tier", "danger")
            out_btn.setCursor(Qt.PointingHandCursor)
            out_btn.clicked.connect(lambda _c=False, pp=p: self._logout(pp))
            out_btn.installEventFilter(self)
            bottom.addWidget(out_btn)
            self._card_focus_widgets.append(out_btn)
        else:
            in_btn = QPushButton("登录" if webengine_available() else "配置凭据", card)
            in_btn.setProperty("tier", "primary")
            in_btn.setCursor(Qt.PointingHandCursor)
            in_btn.clicked.connect(lambda _c=False, pp=p: self._login(pp, verify=False))
            in_btn.installEventFilter(self)
            bottom.addWidget(in_btn)
            self._card_focus_widgets.append(in_btn)

        chk_btn = QPushButton("核验", card)
        chk_btn.setCursor(Qt.PointingHandCursor)
        chk_btn.clicked.connect(lambda _c=False, pp=p: self._check_one(pp))
        chk_btn.installEventFilter(self)
        bottom.addWidget(chk_btn)
        self._card_focus_widgets.append(chk_btn)
        lay.addLayout(bottom)
        return card

    def _change_cookie_mode(self, p: str, mode: str) -> None:
        base_map = self._draft_cookies if self._draft_cookies is not None else self._committed_cookies
        draft = copy.deepcopy(base_map)
        entry = dict(draft.get(p) or {"mode": "auto", "file": "", "browser": "firefox"})
        if mode == "file":
            f, _ = QFileDialog.getOpenFileName(self, f"选择 {p} 的 cookies.txt", "", "Cookie 文件 (*.txt);;所有文件 (*)")
            if not f:
                self.refresh()
                return
            entry["mode"] = "file"
            entry["file"] = f
        else:
            entry["mode"] = mode
        draft[p] = entry

        if draft == self._committed_cookies:
            self._draft_cookies = None
        else:
            self._draft_cookies = draft
        self._last_save_error = ""
        self._sync_dirty_bar()
        self._status_lbl.setText(
            f"已暂存 {PLATFORM_LABELS[Platform(p)]} 的 Cookie 来源为「{mode}」（点击保存生效）"
            if self.is_dirty()
            else f"{PLATFORM_LABELS[Platform(p)]} Cookie 来源与已保存设置一致"
        )

    def _login(self, p: str, *, verify: bool = False) -> None:
        dlg = LoginBrowser(p, self, self._host.s, verify=verify)
        res = dlg.exec()
        saved = res == QDialog.Accepted or getattr(dlg, "result", "") in ("saved", "verified") or is_logged_in(p)
        dlg.deleteLater()
        if saved and getattr(self._host, "_bulk_dispatcher", None) is not None:
            try:
                self._host._bulk_dispatcher.login_saved(p)
            except Exception:
                pass
        self._host.refresh_queued_specs()
        self.refresh()
        self._status_lbl.setText(
            f"已刷新 {PLATFORM_LABELS[Platform(p)]} 授权状态"
            if saved
            else f"{PLATFORM_LABELS[Platform(p)]} 登录弹窗已关闭（未保存新凭据）"
        )

    def _logout(self, p: str) -> None:
        if not confirm_logout(self, p):
            return
        try:
            logout(p, self._host.s, keep_choice=True)
        except OSError as exc:
            reason = mask_credential_summary(str(exc))
            self._last_save_error = f"退出 {PLATFORM_LABELS[Platform(p)]} 失败（{reason}）；请检查 Cookie 文件权限后重试。"
        self._host.refresh_queued_specs()
        self.refresh()

    def _check_one(self, p: str) -> None:
        label = PLATFORM_LABELS[Platform(p)]
        self._status_lbl.setText(f"正在后台核验 {label} 登录状态…")
        settings_copy = self._host.s

        def _work(_stop):
            return CK.check_login(p, settings_copy, "")

        w = FnWorker(_work)
        self._check_workers.append(w)

        def _done(res, err):
            if w in self._check_workers:
                self._check_workers.remove(w)
            release(w)
            if self._closed:
                return
            if err:
                safe_err = mask_credential_summary(str(err))
                self._status_lbl.setText(f"{label} 核验出错：{safe_err}")
            else:
                safe_detail = mask_credential_summary(str(getattr(res, "detail", str(res))))
                self._status_lbl.setText(f"{label} 核验：{safe_detail}")
            self.refresh()

        QObject.connect(w, SIGNAL("done(PyObject,PyObject)"), self, _done, Qt.QueuedConnection)
        w.start()

    def shutdown(self) -> None:
        self._closed = True
        for w in list(self._check_workers):
            w.cancel()
            disconnect_all(w.done)
            release(w)
        self._check_workers.clear()

    def done(self, result: int) -> None:  # noqa: N802
        self.shutdown()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802
        if not self._force_closing and self.is_dirty():
            if not self._confirm_and_handle_dirty():
                event.ignore()
                return
        self.shutdown()
        super().closeEvent(event)

    def _open_proxy_manager(self) -> None:
        from ..proxy_manager_dialog import ProxyManagerDialog

        dlg = ProxyManagerDialog(self, manager=self._host.proxy_manager())
        dlg.exec()
        dlg.deleteLater()

    def _open_zlib_login(self) -> None:
        from ..zlib_login_dialog import ZlibLoginDialog

        dlg = ZlibLoginDialog(self, proxy=self._host.s.proxy_for("sites"))
        dlg.exec()
        dlg.deleteLater()
        self.refresh()

    def _open_cnhifi_login(self) -> None:
        from ..cnhifi_login_dialog import CnhifiLoginDialog

        dlg = CnhifiLoginDialog(self, proxy=self._host.s.proxy_for("sites"))
        dlg.changed.connect(self.credentials_changed)
        dlg.exec()
        dlg.deleteLater()
        self.refresh()
