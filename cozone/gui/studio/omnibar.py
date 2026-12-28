"""Studio Top OmniBar, live IntentPopover, and quick status capsules."""
from __future__ import annotations

import re
import sys
import time
from urllib.parse import urlsplit  # noqa: F401
from PySide6.QtCore import QEasingCurve, QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, QTimer, Qt, SIGNAL, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
)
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
from ...core.global_resume_hub import (
    GlobalResumeHub,
    ResumeEntry,
    is_private_portal_entry,
    shared_global_resume_hub,
)
from ...core.platform_groups import ALL_NETDISK_SET, LOGIN_PROMPT_NETDISK_KEYS
from ...core.path_preview import describe_path
from ...core.search_history_store import shared_search_history_store, should_record_query
from ...core.netdisk_pwd import text_pwd
from .motion import _qt_valid, animate_property, attach_console_hover, motion_enabled, spring_curve, stop_animations_for
from .qt_utils import fmt_bytes
from .search_history_bar import SearchHistoryBar
from .theme import (
    ensure_wcag_contrast as _theme_ensure_wcag_contrast,
    format_shortcut_display,
    mono_font,
    relative_luminance as _rel_luminance,  # noqa: F401
    studio_theme,
    wcag_contrast_ratio as _wcag_contrast,  # noqa: F401
)
from .widgets import PlatformAvatar, StatusBadge, _bind_theme_changed, attach_elevation

_CONTRAST_FALLBACK_TOKENS: tuple[str, ...] = ("text", "accent_fg", "surface", "bg", "accent_hover", "card")


def _ensure_contrast(fg_hex: str, bg_hex: str, *, min_ratio: float = 4.5, fallback_hex: str = "") -> str:
    bg = QColor(bg_hex)
    if not bg.isValid():
        fg = QColor(fg_hex)
        return fg.name() if fg.isValid() else studio_theme.token("text")
    res = _theme_ensure_wcag_contrast(
        fg_hex,
        bg_hex,
        min_ratio=min_ratio,
        fallback_hex=fallback_hex or studio_theme.token("text"),
    )
    return res.name() if isinstance(res, QColor) else str(res)


def _measure_text_height(font: QFont, sample: str = "粘贴下载链接中文Agqy0123") -> int:
    fm = QFontMetrics(font)
    return max(int(fm.height()), int(fm.boundingRect(sample).height()))


def _scaled_mono_font(widget: QWidget, ratio: float = 0.90, *, bold: bool = False) -> QFont:
    app = QApplication.instance()
    base_pt = float(app.font().pointSizeF()) if isinstance(app, QApplication) and app.font().pointSizeF() > 0 else float(widget.font().pointSizeF())
    if base_pt <= 0:
        base_pt = 9.5 * max(85, min(130, int(getattr(studio_theme, "scale_pct", 100) or 100))) / 100.0
    return mono_font(round(max(7.8, base_pt * ratio), 2), bold=bold)


def _set_qss_if_changed(widget: QWidget, qss: str) -> bool:
    if widget.styleSheet() != qss:
        widget.setStyleSheet(qss)
        return True
    return False


def _ui_font_sig(widget: QWidget) -> tuple[str, float, int]:
    app = QApplication.instance()
    f = app.font() if isinstance(app, QApplication) else widget.font()
    return (str(f.family()), round(float(f.pointSizeF()), 2), int(f.pixelSize()))


def _theme_state_sig() -> tuple[str, str, str, int]:
    return (
        str(studio_theme.name),
        str(studio_theme.accent_key),
        str(studio_theme.density),
        int(getattr(studio_theme, "scale_pct", 100) or 100),
    )

_MUSIC_DOMAIN_MARKERS: tuple[str, ...] = (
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
_RAW_PLAYBACK_ERROR_RE = re.compile(
    r"(?:PlaybackError|QingGatewayError|MusicProviderError|MediaTransportError|PlaylistError|"
    r"RuntimeError|ValueError|OSError|TimeoutError|ConnectionError)\s*:",
    re.IGNORECASE,
)
_FAILED_PLAYBACK_TEXT_RE = re.compile(
    r"(?:播放解析失败|播放异常|切歌解析失败|暂无可用音源|PlaybackError)",
    re.IGNORECASE,
)
_STALE_PLAYING_SEG_RE = re.compile(
    r"(?:^|\s*[·|]\s*)(?:♪\s*)?(?:正在播放|播放中|音乐播放)(?=$|\s*[·|]\s*)"
)
_RETIRED_MUSIC_PLAYER_PROGRESS_RE = re.compile(
    r"^(?:(?:队列|歌单)\s*\d+/\d+(?:\s*·\s*\d{1,2}:\d{2}(?::\d{2})?)?|\d{1,2}:\d{2}(?::\d{2})?|本地无损)$"
)
_MAX_RESUME_CHIPS = 4
_ACTIVE_SURFACE_LABELS: dict[str, str] = {
    "cinema": "影院",
    "live": "直播",
    "ebook": "电子书",
    "music": "音乐下载",
}
_ACTIVE_SURFACE_ICONS: dict[str, str] = {
    "cinema": "film",
    "live": "tv",
    "ebook": "book",
    "music": "music",
}


def _has_raw_playback_error(text: str) -> bool:
    txt = str(text or "").strip()
    if not txt:
        return False
    return bool(_RAW_PLAYBACK_ERROR_RE.search(txt) or _FAILED_PLAYBACK_TEXT_RE.search(txt))


def _sanitize_resume_copy(text: str) -> str:
    txt = " ".join(str(text or "").split()).strip()
    if not txt:
        return ""
    if _has_raw_playback_error(txt):
        return ""
    cleaned = _STALE_PLAYING_SEG_RE.sub("", txt).strip(" ·|-:：")
    cleaned = cleaned.lstrip("♪").strip()
    return cleaned


def _is_music_download_entry(entry: ResumeEntry) -> bool:
    if not isinstance(entry, ResumeEntry) or entry.workspace != "music":
        return False
    payload = entry.payload if isinstance(entry.payload, dict) else {}
    if str(payload.get("kind") or "").strip().lower() == "music_download_queue":
        return True
    if str(payload.get("target_page") or "").strip().lower() == "music_discover":
        return True
    return any(k in payload for k in ("active_downloads", "queued_downloads", "done_downloads", "active", "done"))


def _is_retired_music_player_entry(entry: ResumeEntry) -> bool:
    if not isinstance(entry, ResumeEntry) or entry.workspace != "music":
        return False
    if _is_music_download_entry(entry):
        return False
    payload = entry.payload if isinstance(entry.payload, dict) else {}
    target_page = str(payload.get("target_page") or "").strip().lower()
    origin = str(payload.get("origin") or "").strip().lower()
    return target_page in ("music_player", "music_library") or origin in (
        "music_last_session.json",
        "music_library.db",
    )


def _resume_surface_label(entry: ResumeEntry) -> str:
    return _ACTIVE_SURFACE_LABELS.get(entry.workspace, entry.workspace_label)


def _resume_surface_icon(entry: ResumeEntry) -> str:
    if entry.workspace == "music" and _is_music_download_entry(entry):
        return "download"
    return _ACTIVE_SURFACE_ICONS.get(entry.workspace, entry.icon_name)


def _resume_surface_tip_prefix(entry: ResumeEntry) -> str:
    if entry.workspace == "cinema":
        return "继续影院"
    if entry.workspace == "live":
        return "切换直播"
    if entry.workspace == "ebook":
        return "继续阅读"
    if entry.workspace == "music":
        return "打开音乐下载"
    return f"继续{entry.workspace_label}"


def _normalize_resume_display_fields(entry: ResumeEntry) -> tuple[str, str, str]:
    """Return (title, subtitle, progress) with retired music-player copy cleanly normalized."""
    clean_title = _sanitize_resume_copy(entry.title) or str(entry.title or "").strip()
    clean_sub = _sanitize_resume_copy(entry.subtitle)
    clean_prog = _sanitize_resume_copy(entry.progress_label)
    if entry.workspace == "music":
        if clean_sub in ("音乐播放", "本地曲库"):
            clean_sub = ""
        if _is_retired_music_player_entry(entry) or _RETIRED_MUSIC_PLAYER_PROGRESS_RE.match(clean_prog):
            clean_prog = "前往下载"
        elif not clean_prog:
            clean_prog = "音乐下载队列"
    return (clean_title, clean_sub, clean_prog)


def _format_music_download_queue_entry(
    *,
    active: int = 0,
    queued: int = 0,
    done: int = 0,
    failed: int = 0,
    speed_bps: float = 0.0,
    recent_title: str = "",
    quality_label: str = "",
    updated_at: float | None = None,
) -> ResumeEntry | None:
    """Build a normalized Music Downloader active/recent download queue ResumeEntry."""
    act = max(0, int(active or 0))
    que = max(0, int(queued or 0))
    fin = max(0, int(done or 0))
    err = max(0, int(failed or 0))
    spd = max(0.0, float(speed_bps or 0.0))
    raw_title = _sanitize_resume_copy(recent_title)
    qual = _sanitize_resume_copy(quality_label)
    if act == 0 and que == 0 and fin == 0 and err == 0 and not raw_title:
        return None
    title = raw_title or ("并发下载队列" if (act > 0 or que > 0) else "最近下载记录")
    subtitle = f"{qual} · 聚合下载" if qual else "聚合下载"
    if act > 0 and spd > 0.0:
        prog = f"下载中 {act} · {fmt_bytes(spd)}/s"
    elif act > 0 and que > 0:
        prog = f"下载中 {act} · 排队 {que}"
    elif act > 0:
        prog = f"下载中 {act} 首"
    elif que > 0:
        prog = f"排队 {que} 首"
    elif fin > 0 and err > 0:
        prog = f"已下载 {fin} · 失败 {err}"
    elif fin > 0:
        prog = f"已下载 {fin} 首"
    elif err > 0:
        prog = f"失败 {err} 首"
    else:
        prog = "最近下载"
    ts = float(updated_at) if updated_at is not None else time.time()
    entry = ResumeEntry(
        workspace="music",
        item_id="music:download_queue",
        title=title,
        subtitle=subtitle,
        progress_label=prog,
        position_value=float(act + que) if (act + que) > 0 else float(fin),
        updated_at=ts,
        payload={
            "kind": "music_download_queue",
            "target_page": "music_discover",
            "active": act,
            "queued": que,
            "done": fin,
            "failed": err,
            "speed_bps": round(spd, 2),
            "quality_label": qual,
            "recent_title": raw_title,
        },
    )
    return None if is_private_portal_entry(entry) else entry


def _is_invalid_resume_entry(entry: object) -> bool:
    if not isinstance(entry, ResumeEntry):
        return True
    payload = entry.payload if isinstance(entry.payload, dict) else {}
    if (
        bool(payload.get("playback_invalid"))
        or bool(payload.get("invalid"))
        or bool(payload.get("failed"))
        or str(payload.get("status") or "").strip().lower() in ("error", "failed", "invalid")
    ):
        return True
    if _has_raw_playback_error(entry.title):
        return True
    if entry.workspace == "music" and (
        _has_raw_playback_error(entry.subtitle) or _has_raw_playback_error(entry.progress_label)
    ):
        return True
    return not bool(_sanitize_resume_copy(entry.title))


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
    music_open_requested = Signal(str)   # Music URL -> open directly in Music Downloader
    resume_requested = Signal(object)    # ResumeEntry -> instant cross-workspace resume

    def __init__(self, host: QWidget, anchor: QWidget):
        super().__init__(host)
        self.setObjectName("studioPopover")
        self.setAccessibleName("链接解析浮层")
        attach_elevation(self, blur=28, y_offset=8, alpha=110)
        self._anchor = anchor
        self._override_anchor: QWidget | None = None
        self._extra_anchors: tuple[QWidget, ...] = ()
        self._raw = ""
        self._watching = False
        self._probe_gen = 0
        self._probe_worker = None
        self._probe_fn = None
        pop_dict = self.__dict__

        def _release_probe_on_destroy(*_args) -> None:
            pw = pop_dict.pop("_probe_worker", None)
            if pw is not None:
                try:
                    from ..qthreads import disconnect_all, release

                    pw.cancel()
                    disconnect_all(pw.done)
                    release(pw)
                except Exception:
                    pass

        self.destroyed.connect(_release_probe_on_destroy)
        self._resume_entries: list[ResumeEntry] = []
        self._resume_suppressed = False
        self._theme_dirty = True
        self._resume_chips_dirty = False
        self._history_chips_dirty = False
        self._applied_theme_sig: tuple | None = None
        self._metrics_sig: tuple | None = None
        self._resume_harden_sig: tuple | None = None
        self._history_harden_sig: tuple | None = None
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
        close_btn.setFocusPolicy(Qt.StrongFocus)
        close_btn.setAccessibleName("收起链接解析浮层")
        close_btn.setToolTip("收起浮层")
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.clicked.connect(self.dismiss)
        self._close_btn = close_btn
        top.addWidget(close_btn)
        root.addLayout(top)

        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.pwd_edit = QLineEdit(self)
        self.pwd_edit.setPlaceholderText("提取码（若有）")
        self.pwd_edit.setAccessibleName("网盘提取码")
        self.pwd_edit.setFocusPolicy(Qt.StrongFocus)
        self.pwd_edit.setMinimumWidth(130)
        self.pwd_edit.returnPressed.connect(self._on_submit)
        self.pwd_edit.hide()
        bottom.addWidget(self.pwd_edit)

        self.login_hint_btn = QPushButton("", self)
        self.login_hint_btn.setProperty("tier", "ghost")
        self.login_hint_btn.setFocusPolicy(Qt.StrongFocus)
        self.login_hint_btn.setAccessibleName("平台登录状态")
        self.login_hint_btn.setCursor(Qt.PointingHandCursor)
        self.login_hint_btn.hide()
        self._login_plat = ""
        self.login_hint_btn.clicked.connect(lambda: self.login_requested.emit(self._login_plat) if self._login_plat else None)
        bottom.addWidget(self.login_hint_btn)

        bottom.addStretch(1)
        self.discover_all_btn = QPushButton("三源齐搜", self)
        self.discover_all_btn.setProperty("tier", "ghost")
        self.discover_all_btn.setFocusPolicy(Qt.StrongFocus)
        self.discover_all_btn.setAccessibleName("三源齐搜")
        self.discover_all_btn.setCursor(Qt.PointingHandCursor)
        self.discover_all_btn.setToolTip("同时搜索磁力、网盘和电子书")
        self.discover_all_btn.clicked.connect(self._on_discover_all_clicked)
        self.discover_all_btn.hide()
        bottom.addWidget(self.discover_all_btn)

        self.discover_btn = QPushButton("搜磁力 / 网盘 / 电子书", self)
        self.discover_btn.setProperty("tier", "secondary")
        self.discover_btn.setFocusPolicy(Qt.StrongFocus)
        self.discover_btn.setAccessibleName("搜磁力网盘或电子书")
        self.discover_btn.setCursor(Qt.PointingHandCursor)
        self.discover_btn.clicked.connect(self._on_discover_clicked)
        self.discover_btn.hide()
        bottom.addWidget(self.discover_btn)

        self.discover_netdisk_btn = QPushButton("搜网盘", self)
        self.discover_netdisk_btn.setProperty("tier", "primary")
        self.discover_netdisk_btn.setFocusPolicy(Qt.StrongFocus)
        self.discover_netdisk_btn.setAccessibleName("搜索网盘资源")
        self.discover_netdisk_btn.setCursor(Qt.PointingHandCursor)
        self.discover_netdisk_btn.clicked.connect(self._on_discover_netdisk_clicked)
        self.discover_netdisk_btn.hide()
        bottom.addWidget(self.discover_netdisk_btn)

        self.scrape_web_btn = QPushButton("提取网页分享…", self)
        self.scrape_web_btn.setProperty("tier", "secondary")
        self.scrape_web_btn.setFocusPolicy(Qt.StrongFocus)
        self.scrape_web_btn.setAccessibleName("提取网页分享链接")
        self.scrape_web_btn.setCursor(Qt.PointingHandCursor)
        self.scrape_web_btn.setToolTip("提取网页中的网盘和磁力链接")
        self._scrape_target = ""
        self.scrape_web_btn.clicked.connect(
            lambda: (self.dismiss(), self.scrape_web_requested.emit(self._scrape_target or self._raw))
        )
        self.scrape_web_btn.hide()
        bottom.addWidget(self.scrape_web_btn)

        self.open_music_btn = QPushButton("在音乐下载器打开", self)
        self.open_music_btn.setProperty("tier", "primary")
        self.open_music_btn.setFocusPolicy(Qt.StrongFocus)
        self.open_music_btn.setAccessibleName("在音乐下载器打开")
        self.open_music_btn.setCursor(Qt.PointingHandCursor)
        self.open_music_btn.setToolTip("在音乐下载器打开并解析")
        self.open_music_btn.clicked.connect(
            lambda: (self.dismiss(), self.music_open_requested.emit(self._raw))
        )
        self.open_music_btn.hide()
        bottom.addWidget(self.open_music_btn)

        self.submit_btn = QPushButton("加入传输队列", self)
        self.submit_btn.setProperty("tier", "primary")
        self.submit_btn.setFocusPolicy(Qt.StrongFocus)
        self.submit_btn.setAccessibleName("加入传输队列")
        self.submit_btn.setCursor(Qt.PointingHandCursor)
        self.submit_btn.clicked.connect(self._on_submit)
        bottom.addWidget(self.submit_btn)
        root.addLayout(bottom)

        self._action_btns: tuple[QPushButton, ...] = (
            self._close_btn,
            self.login_hint_btn,
            self.discover_all_btn,
            self.discover_btn,
            self.discover_netdisk_btn,
            self.scrape_web_btn,
            self.open_music_btn,
            self.submit_btn,
        )

        self._resume_box = QFrame(self)
        self._resume_box.setObjectName("studioResumeBar")
        self._resume_box.setStyleSheet("background: transparent; border: none;")
        res_lay = QVBoxLayout(self._resume_box)
        res_lay.setContentsMargins(0, 2, 0, 2)
        res_lay.setSpacing(4)
        self._resume_hdr = QLabel("继续上次：", self._resume_box)
        self._resume_hdr.setProperty("role", "muted")
        res_lay.addWidget(self._resume_hdr)
        chip_btns: list[QPushButton] = []
        for idx in range(_MAX_RESUME_CHIPS):
            cbtn = QPushButton("", self._resume_box)
            cbtn.setObjectName("studioResumeChipBtn")
            cbtn.setProperty("tier", "secondary")
            cbtn.setProperty("_resume_index", -1)
            cbtn.setFocusPolicy(Qt.StrongFocus)
            cbtn.setAccessibleName(f"继续上次项目 {idx + 1}")
            cbtn.setCursor(Qt.PointingHandCursor)
            cbtn.clicked.connect(lambda _c=False, i=idx: self._on_resume_chip_clicked(i))
            cbtn.hide()
            res_lay.addWidget(cbtn)
            chip_btns.append(cbtn)
        self._resume_chip_btns: tuple[QPushButton, ...] = tuple(chip_btns)
        self._resume_box.hide()
        root.addWidget(self._resume_box)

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
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme(force=True)
        self.hide()

    def apply_theme(self, *, force: bool = False) -> None:
        if not _qt_valid(self):
            return
        if not force and not self.isVisible() and self._applied_theme_sig is not None:
            self._theme_dirty = True
            return
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        theme_sig = (dpr, _theme_state_sig(), _ui_font_sig(self))
        if not force and not self._theme_dirty and theme_sig == self._applied_theme_sig:
            return
        card_hex = studio_theme.token("card")
        input_hex = studio_theme.token("input")
        border_strong = studio_theme.token("border_strong")
        accent_hex = studio_theme.token("accent")
        hover_hex = studio_theme.token("hover")
        text_fg = _ensure_contrast(studio_theme.token("text"), card_hex)
        muted_fg = _ensure_contrast(studio_theme.token("muted"), card_hex, fallback_hex=text_fg)
        inp_fg = _ensure_contrast(studio_theme.token("text"), input_hex)
        inp_ph = _ensure_contrast(studio_theme.token("muted"), input_hex, fallback_hex=inp_fg)

        _set_qss_if_changed(self.title_lbl, f"color: {text_fg}; background: transparent;")
        _set_qss_if_changed(self.path_lbl, f"color: {muted_fg}; background: transparent;")
        self._apply_probe_label_contrast()

        pwd_pal = self.pwd_edit.palette()
        pwd_pal.setColor(QPalette.Text, QColor(inp_fg))
        pwd_pal.setColor(QPalette.PlaceholderText, QColor(inp_ph))
        pwd_pal.setColor(QPalette.Base, QColor(input_hex))
        self.pwd_edit.setPalette(pwd_pal)

        btn_py = max(4, studio_theme.metric("btn_py"))
        btn_px = max(10, studio_theme.metric("btn_px"))
        ghost_qss = (
            f"QPushButton {{ background: transparent; color: {muted_fg}; border: 1px solid transparent; "
            f"border-radius: 8px; padding: {btn_py}px {btn_px}px; font-weight: 500; }}"
            f"QPushButton:hover {{ background: {hover_hex}; color: {text_fg}; }}"
            f"QPushButton:focus {{ border: 1.5px solid {accent_hex}; color: {text_fg}; }}"
        )
        for gb in (self._close_btn, self.login_hint_btn, self.discover_all_btn):
            _set_qss_if_changed(gb, ghost_qss)

        pwd_th = _measure_text_height(self.pwd_edit.font(), "缺码兜底提取码Agqy")
        pwd_pv = max(4, round(pwd_th * 0.22))
        _set_qss_if_changed(
            self.pwd_edit,
            f"QLineEdit {{ background: {input_hex}; color: {inp_fg}; border: 1px solid {border_strong}; "
            f"border-radius: 8px; padding: {pwd_pv}px 10px; }}"
            f"QLineEdit:focus {{ border: 1.5px solid {accent_hex}; }}",
        )

        self._applied_theme_sig = theme_sig
        self._theme_dirty = False
        self._sync_metrics_layout()
        if self.isVisible():
            self._harden_resume_bar()
            self._harden_history_bar()
            self.place()
        else:
            self._resume_harden_sig = None
            self._history_harden_sig = None
            if self._resume_entries:
                self._resume_chips_dirty = True
            self._history_chips_dirty = True
        self.update()

    def _apply_probe_label_contrast(self) -> None:
        card_hex = studio_theme.token("card")
        role = str(self.probe_lbl.property("role") or "muted").strip()
        tok = "err" if role == "err_strong" else ("warn" if role == "warn_strong" else "muted")
        fg = _ensure_contrast(studio_theme.token(tok), card_hex, fallback_hex=studio_theme.token("text"))
        weight = " font-weight: 600;" if role in ("err_strong", "warn_strong") else ""
        _set_qss_if_changed(self.probe_lbl, f"color: {fg}; background: transparent;{weight}")

    def _sync_metrics_layout(self) -> None:
        if not _qt_valid(self):
            return
        width_bucket = max(0, int(self.width()) // 64)
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        theme_key = _theme_state_sig()
        mode = (
            tuple(b.text().strip() for b in self._action_btns if not b.isHidden()),
            round(float(self.title_lbl.font().pointSizeF()), 2),
            round(float(self.path_lbl.font().pointSizeF()), 2),
            round(float(self.pwd_edit.font().pointSizeF()), 2),
            _ui_font_sig(self),
        )
        sig = (width_bucket, dpr, theme_key, mode)
        if sig == self._metrics_sig:
            return
        title_h = _measure_text_height(self.title_lbl.font(), "已识别链接中文Agqy")
        path_h = _measure_text_height(self.path_lbl.font(), "预计保存路径中文Agqy")
        self.title_lbl.setMinimumHeight(title_h + 2)
        self.path_lbl.setMinimumHeight(path_h + 2)

        pwd_fm = QFontMetrics(self.pwd_edit.font())
        pwd_th = _measure_text_height(self.pwd_edit.font(), "缺码兜底提取码Agqy")
        pwd_pv = max(4, round(pwd_th * 0.22))
        self.pwd_edit.setMinimumHeight(max(32, pwd_th + 2 * pwd_pv + 6))
        self.pwd_edit.setMinimumWidth(max(130, pwd_fm.boundingRect("缺码兜底提取码").width() + 28))

        btn_py = max(4, studio_theme.metric("btn_py"))
        for btn in self._action_btns:
            sample = btn.text().strip() or "加入传输队列Agqy"
            bt_h = _measure_text_height(btn.font(), sample)
            btn.setMinimumHeight(max(30, bt_h + 2 * btn_py + 6))
        self._metrics_sig = sig

    @staticmethod
    def _format_resume_chip_label(entry: ResumeEntry, *, max_chars: int = 44) -> str:
        clean_title, clean_sub, prog = _normalize_resume_display_fields(entry)
        surface_lbl = _resume_surface_label(entry)
        sub_part = f"（{clean_sub}）" if clean_sub and clean_sub not in clean_title else ""
        head = f"{surface_lbl} · {clean_title}{sub_part}"
        if len(head) > max_chars:
            head = f"{head[: max(12, max_chars - 1)]}…"
        if prog and " · " in prog and clean_sub:
            p_head, p_tail = prog.split(" · ", 1)
            stem = p_head.rstrip("…").strip()
            if stem and stem in clean_sub:
                prog = p_tail
        return f"{head}  ·  {prog}" if prog else head

    def _sync_resume_chip_widgets(self) -> None:
        clean = self._resume_entries
        for idx, btn in enumerate(self._resume_chip_btns):
            if idx < len(clean):
                entry = clean[idx]
                safe_title, _safe_sub, safe_prog = _normalize_resume_display_fields(entry)
                tip_prefix = _resume_surface_tip_prefix(entry)
                btn.setProperty("_resume_index", idx)
                btn.setProperty("_resume_workspace", entry.workspace)
                btn.setText(self._format_resume_chip_label(entry))
                btn.setAccessibleName(
                    f"{tip_prefix} {safe_title} {safe_prog}".strip()
                )
                tip = f"{tip_prefix}：{safe_title}"
                btn.setToolTip(tip if len(tip) <= 18 else f"{tip[:17]}…")
                btn.setIcon(studio_theme.icon(_resume_surface_icon(entry), "accent", 14))
                btn.show()
            else:
                btn.setProperty("_resume_index", -1)
                btn.setProperty("_resume_workspace", "")
                btn.setText("")
                btn.setAccessibleName(f"继续上次项目 {idx + 1}")
                btn.setToolTip("")
                btn.hide()
        self._resume_box.setVisible(bool(clean) and not self._resume_suppressed)
        self._resume_chips_dirty = False

    def resume_chip_buttons(self) -> tuple[QPushButton, ...]:
        if self._resume_chips_dirty:
            self._sync_resume_chip_widgets()
        return tuple(
            btn
            for idx, btn in enumerate(self._resume_chip_btns)
            if idx < len(self._resume_entries)
        )

    def set_resume_entries(self, entries) -> list[ResumeEntry]:
        clean = [
            e
            for e in (entries or ())
            if isinstance(e, ResumeEntry) and not is_private_portal_entry(e) and not _is_invalid_resume_entry(e)
        ][:_MAX_RESUME_CHIPS]
        self._resume_entries = clean
        if not self.isVisible():
            self._resume_chips_dirty = True
            self._resume_harden_sig = None
            return list(clean)
        self._sync_resume_chip_widgets()
        self._harden_resume_bar()
        self.place()
        return list(clean)

    def _on_resume_chip_clicked(self, index: int) -> None:
        if 0 <= index < len(self._resume_entries):
            entry = self._resume_entries[index]
            if not is_private_portal_entry(entry):
                self.dismiss()
                self.resume_requested.emit(entry)

    def _harden_resume_bar(self, *, force: bool = False) -> None:
        if not _qt_valid(self._resume_box):
            return
        if not force and not self.isVisible():
            self._resume_chips_dirty = True
            return
        if self._resume_chips_dirty:
            self._sync_resume_chip_widgets()
        host = self.parentWidget()
        max_pop_w = max(280, (host.width() - 32) if _qt_valid(host) else 620)
        width_bucket = max_pop_w // 32
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        theme_key = _theme_state_sig()
        mode = (
            tuple((e.workspace, e.item_id, e.title, e.subtitle, e.progress_label) for e in self._resume_entries),
            _ui_font_sig(self),
        )
        sig = (width_bucket, dpr, theme_key, mode)
        if not force and sig == self._resume_harden_sig:
            return
        card_hex = studio_theme.token("card")
        card2_hex = studio_theme.token("card2")
        hover_hex = studio_theme.token("hover")
        border_hex = studio_theme.token("border")
        accent_hex = studio_theme.token("accent")

        hdr_fg = _ensure_contrast(studio_theme.token("muted"), card_hex, fallback_hex=studio_theme.token("text"))
        chip_fg = _ensure_contrast(studio_theme.token("text"), card2_hex)
        hover_fg = _ensure_contrast(studio_theme.token("text"), hover_hex)

        app = QApplication.instance()
        ui_font = QFont(app.font()) if isinstance(app, QApplication) else QFont(self.font())
        base_pt = ui_font.pointSizeF() if ui_font.pointSizeF() > 0 else 9.5
        chip_pt = round(max(8.6, base_pt * 0.94), 1)
        chip_font = QFont(ui_font)
        chip_font.setPointSizeF(chip_pt)

        chip_th = _measure_text_height(chip_font, "继续上次影院电子书音乐下载Agqy0123")
        chip_py = max(3, round(chip_th * 0.16))
        chip_h = max(30, chip_th + 2 * chip_py + 6)
        rad = min(14, chip_h // 2)
        icon_px = max(14, round(chip_th * 0.85))

        self._resume_hdr.setFont(chip_font)
        self._resume_hdr.setMinimumHeight(chip_th + 2)
        _set_qss_if_changed(
            self._resume_hdr,
            f"color: {hdr_fg}; background: {card_hex}; border: none; font-weight: 600;",
        )

        chip_qss = (
            f"QPushButton#studioResumeChipBtn {{ background: {card2_hex}; color: {chip_fg}; "
            f"border: 1px solid {border_hex}; border-radius: {rad}px; "
            f"padding: {chip_py}px 12px; text-align: left; font-weight: 500; }}"
            f"QPushButton#studioResumeChipBtn:hover {{ background: {hover_hex}; color: {hover_fg}; "
            f"border: 1px solid {accent_hex}; }}"
            f"QPushButton#studioResumeChipBtn:focus {{ background: {hover_hex}; color: {hover_fg}; "
            f"border: 1.5px solid {accent_hex}; }}"
        )

        avail_text_w = max(160, max_pop_w - 36 - icon_px - 44)
        fm = QFontMetrics(chip_font)

        max_chip_w = 0
        for idx, btn in enumerate(self._resume_chip_btns):
            btn.setFont(chip_font)
            btn.setFixedHeight(chip_h)
            btn.setIconSize(QSize(icon_px, icon_px))
            _set_qss_if_changed(btn, chip_qss)
            if idx < len(self._resume_entries):
                entry = self._resume_entries[idx]
                raw_lbl = self._format_resume_chip_label(entry, max_chars=52)
                elided = fm.elidedText(raw_lbl, Qt.ElideMiddle, avail_text_w)
                btn.setText(elided)
                btn.setIcon(studio_theme.icon(_resume_surface_icon(entry), "accent", icon_px))
                need_w = min(max_pop_w - 36, fm.horizontalAdvance(elided) + icon_px + 44)
                btn.setMinimumWidth(max(160, need_w))
                max_chip_w = max(max_chip_w, need_w)
            else:
                btn.setMinimumWidth(0)

        self._resume_bar_needed_w = max_chip_w
        self._resume_harden_sig = sig
        if self._resume_box.layout() is not None:
            self._resume_box.layout().activate()
        self._resume_box.updateGeometry()

    def _harden_history_bar(self, *, force: bool = False) -> None:
        """Ensure embedded search history chips maintain WCAG >= 4.5:1 contrast & HiDPI zero-clip heights."""
        if not _qt_valid(self.history_bar):
            return
        if not force and not self.isVisible():
            self._history_chips_dirty = True
            return
        width_bucket = max(0, int(self.width()) // 64)
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        theme_key = _theme_state_sig()
        queries_sig = tuple(self.history_bar.chip_queries())
        sig = (width_bucket, dpr, theme_key, (queries_sig, _ui_font_sig(self)))
        if not force and not self._history_chips_dirty and sig == self._history_harden_sig:
            return
        card_hex = studio_theme.token("card")
        card2_hex = studio_theme.token("card2")
        hover_hex = studio_theme.token("hover")
        border_hex = studio_theme.token("border")
        border_strong = studio_theme.token("border_strong")
        accent_hex = studio_theme.token("accent")

        card_text = _ensure_contrast(studio_theme.token("text"), card_hex)
        card_muted = _ensure_contrast(studio_theme.token("muted"), card_hex, fallback_hex=card_text)
        chip_text = _ensure_contrast(studio_theme.token("text"), card2_hex)
        chip_muted = _ensure_contrast(studio_theme.token("muted"), card2_hex, fallback_hex=chip_text)

        app = QApplication.instance()
        ui_font = QFont(app.font()) if isinstance(app, QApplication) else QFont(self.font())
        base_pt = ui_font.pointSizeF() if ui_font.pointSizeF() > 0 else 9.5
        chip_pt = round(max(8.5, base_pt * 0.92), 1)
        chip_font = QFont(ui_font)
        chip_font.setPointSizeF(chip_pt)

        chip_th = _measure_text_height(chip_font, "最近搜源中文Agqy×")
        chip_h = max(26, chip_th + 10)
        del_sz = max(20, chip_h - 6)
        rad = chip_h // 2

        frame_qss = (
            f"QFrame#studioSearchHistoryChip {{ background: {card2_hex}; border: 1px solid {border_hex}; "
            f"border-radius: {rad}px; }}"
            f"QFrame#studioSearchHistoryChip:hover {{ background: {hover_hex}; border-color: {border_strong}; }}"
        )
        pick_qss = (
            f"QPushButton#studioSearchHistoryPickBtn {{ background: transparent; border: none; color: {chip_muted}; "
            f"font-size: {chip_pt}pt; padding: 2px 3px 2px 8px; }}"
            f"QPushButton#studioSearchHistoryPickBtn:hover {{ color: {chip_text}; }}"
            f"QPushButton#studioSearchHistoryPickBtn:focus {{ color: {chip_text}; }}"
        )
        del_qss = (
            f"QPushButton#studioSearchHistoryDelBtn {{ background: transparent; border: none; border-radius: {del_sz // 2}px; "
            f"color: {chip_muted}; font-size: {chip_pt}pt; padding: 0px; }}"
            f"QPushButton#studioSearchHistoryDelBtn:hover {{ background: {border_hex}; color: {chip_text}; }}"
            f"QPushButton#studioSearchHistoryDelBtn:focus {{ border: 1px solid {accent_hex}; color: {chip_text}; }}"
        )
        clear_qss = (
            f"QPushButton#studioSearchHistoryClearBtn {{ background: transparent; border: 1px solid transparent; "
            f"border-radius: {rad}px; color: {card_muted}; font-size: {chip_pt}pt; padding: 2px 8px; }}"
            f"QPushButton#studioSearchHistoryClearBtn:hover {{ background: {hover_hex}; border-color: {border_hex}; color: {card_text}; }}"
            f"QPushButton#studioSearchHistoryClearBtn:focus {{ border-color: {accent_hex}; color: {card_text}; }}"
        )

        lbl_total_w = 0
        for lbl in self.history_bar.findChildren(QLabel):
            lbl.setFont(chip_font)
            lbl.setMinimumHeight(chip_th + 2)
            lw = QFontMetrics(chip_font).horizontalAdvance(lbl.text()) + 6
            lbl.setMinimumWidth(lw)
            _set_qss_if_changed(lbl, f"color: {card_muted}; background: transparent;")
            lbl_total_w += lw

        chip_widths: list[int] = []
        for chip in self.history_bar.findChildren(QFrame, "studioSearchHistoryChip"):
            chip.setFixedHeight(chip_h)
            _set_qss_if_changed(chip, frame_qss)
            pb = chip.findChild(QPushButton, "studioSearchHistoryPickBtn")
            db = chip.findChild(QPushButton, "studioSearchHistoryDelBtn")
            pb_w = 0
            if pb is not None:
                q = str(pb.property("_history_query") or pb.text() or "").strip()
                pb.setFont(chip_font)
                pb.setFixedHeight(max(chip_th + 4, chip_h - 2))
                pb_w = QFontMetrics(chip_font).horizontalAdvance(pb.text()) + 16
                pb.setMinimumWidth(pb_w)
                pb.setFocusPolicy(Qt.StrongFocus)
                if not pb.accessibleName().strip():
                    pb.setAccessibleName(f"搜索历史 {q}")
                _set_qss_if_changed(pb, pick_qss)
            if db is not None:
                q = str(db.property("_history_query") or "").strip()
                db.setFont(chip_font)
                db.setFixedSize(del_sz, del_sz)
                db.setFocusPolicy(Qt.StrongFocus)
                if not db.accessibleName().strip():
                    db.setAccessibleName(f"删除 {q}")
                _set_qss_if_changed(db, del_qss)
            if pb_w > 0:
                cw = pb_w + del_sz + 8
                chip.setMinimumWidth(cw)
                chip_widths.append(cw)
            if chip.layout() is not None:
                chip.layout().activate()
            chip.updateGeometry()

        clr_w = 0
        clr_btn = self.history_bar.findChild(QPushButton, "studioSearchHistoryClearBtn")
        if clr_btn is not None:
            clr_btn.setFont(chip_font)
            clr_btn.setFixedHeight(chip_h)
            clr_w = QFontMetrics(chip_font).horizontalAdvance(clr_btn.text()) + 20
            clr_btn.setMinimumWidth(clr_w)
            clr_btn.setFocusPolicy(Qt.StrongFocus)
            clr_btn.setAccessibleName("清空最近搜源历史")
            _set_qss_if_changed(clr_btn, clear_qss)

        lay_sp = self.history_bar.layout().spacing() if self.history_bar.layout() is not None else 5
        item_cnt = (1 if lbl_total_w else 0) + len(chip_widths) + (1 if clr_w else 0)
        self._history_bar_needed_w = lbl_total_w + sum(chip_widths) + clr_w + max(0, item_cnt - 1) * max(4, lay_sp) + 8
        self._history_harden_sig = sig
        self._history_chips_dirty = False
        self.history_bar.setMinimumHeight(chip_h + 4)
        if self.history_bar.layout() is not None:
            self.history_bar.layout().activate()
        self.history_bar.updateGeometry()

    def _ensure_synced_for_show(self) -> None:
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        theme_sig = (dpr, _theme_state_sig(), _ui_font_sig(self))
        if self._theme_dirty or theme_sig != self._applied_theme_sig:
            self.apply_theme(force=True)
        if self._resume_chips_dirty:
            self._sync_resume_chip_widgets()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        et = event.type()
        dpr_ev = getattr(QEvent, "DevicePixelRatioChange", None)
        if et in (QEvent.FontChange, QEvent.ApplicationFontChange, QEvent.StyleChange) or (dpr_ev is not None and et == dpr_ev):
            if not self.isVisible():
                self._theme_dirty = True
                self._metrics_sig = None
                self._resume_harden_sig = None
                self._history_harden_sig = None
                return
            self._sync_metrics_layout()
            self._harden_resume_bar()
            self._harden_history_bar()
            self.place()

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
        self._harden_history_bar()
        if self.isVisible():
            self.place()

    def _clear_history_queries(self) -> None:
        shared_search_history_store().clear("omnibar")
        self.history_bar.refresh()
        self._harden_history_bar()
        if self.isVisible():
            self.place()

    def show_resume_suggestions(
        self,
        entries=None,
        *,
        anchor: QWidget | None = None,
    ) -> bool:
        self._override_anchor = anchor
        if entries is not None:
            self.set_resume_entries(entries)
        self._ensure_synced_for_show()
        self._resume_suppressed = False
        has_resume = bool(self._resume_entries)
        self._resume_box.setVisible(has_resume)
        self._harden_resume_bar(force=True)

        self.history_bar.set_suppressed(False)
        self.history_bar.refresh()
        self._harden_history_bar(force=True)
        has_hist = bool(self.history_bar.chip_queries())
        if not has_resume and not has_hist:
            return False

        self._raw = ""
        self._probe_gen += 1
        self.probe_lbl.hide()
        self.probe_lbl.clear()
        self._apply_probe_label_contrast()
        if has_resume:
            self.avatar.set_platform("unknown", "续")
            self.title_lbl.setText("继续上次进度")
            self.kind_badge.set_badge(f"{len(self._resume_entries)} 项最近记录", "accent")
            self.path_lbl.setText("影院续看 · 直播频道 · 电子书续读 · 音乐下载")
        else:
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
        self.history_bar.setVisible(has_hist)
        self._sync_metrics_layout()
        self.place()
        self.show()
        self.raise_()
        if not self._watching and QApplication.instance() is not None:
            QApplication.instance().installEventFilter(self)
            self._watching = True
        return True

    def show_recent_history(self) -> bool:
        self._override_anchor = None
        self._ensure_synced_for_show()
        self._resume_suppressed = True
        self._resume_box.hide()
        self.history_bar.set_suppressed(False)
        self.history_bar.refresh()
        self._harden_history_bar(force=True)
        if not self.history_bar.chip_queries():
            return False
        self._raw = ""
        self._probe_gen += 1
        self.probe_lbl.hide()
        self.probe_lbl.clear()
        self._apply_probe_label_contrast()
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
        self._sync_metrics_layout()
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
        self._override_anchor = None
        self._ensure_synced_for_show()
        self._resume_suppressed = True
        self._resume_box.hide()
        self._raw = raw.strip()
        self._probe_gen += 1
        if not self._raw:
            self.dismiss()
            return
        self.probe_lbl.hide()
        self.probe_lbl.clear()
        self._apply_probe_label_contrast()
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
            new_tier = "secondary" if music_target else "primary"
            if self.submit_btn.property("tier") != new_tier:
                self.submit_btn.setProperty("tier", new_tier)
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
                    "音乐下载"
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
                    from ...core.netdisk_pwd import pwd_from_query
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
        if count == 0:
            self.history_bar.refresh()
            self._harden_history_bar(force=True)
        self._sync_metrics_layout()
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
        w = FnWorker(_work, abandon=True)
        self._probe_worker = w
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, wk=w, ho=host_obj: self._on_probe_done(g, wk, res, err, ho),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_probe_done(self, gen: int, worker, res, err, host_obj) -> None:
        from ..qthreads import release

        if worker is not None and worker is self.__dict__.get("_probe_worker"):
            self._probe_worker = None
        release(worker)
        if not _qt_valid(self):
            return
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
                new_role = "err_strong"
                self.submit_btn.setText("分享已失效，仍可重试")
            elif res.quota_warning:
                new_role = "warn_strong"
            else:
                new_role = "muted"
            if self.probe_lbl.property("role") != new_role:
                self.probe_lbl.setProperty("role", new_role)
                self.probe_lbl.style().unpolish(self.probe_lbl)
                self.probe_lbl.style().polish(self.probe_lbl)
            self._apply_probe_label_contrast()
            self.probe_lbl.show()
        self._sync_metrics_layout()
        self.place()

    def set_extra_anchors(self, *widgets: QWidget) -> None:
        self._extra_anchors = tuple(w for w in widgets if w is not None)

    def _effective_anchor(self) -> QWidget | None:
        if self._override_anchor is not None and _qt_valid(self._override_anchor) and self._override_anchor.isVisible():
            return self._override_anchor
        if _qt_valid(self._anchor) and self._anchor.isVisible():
            return self._anchor
        if self._override_anchor is not None and _qt_valid(self._override_anchor):
            return self._override_anchor
        return self._anchor if _qt_valid(self._anchor) else None

    def place(self) -> None:
        host = self.parentWidget()
        anchor = self._effective_anchor()
        if not _qt_valid(host) or anchor is None:
            return
        pos = anchor.mapTo(host, QPoint(0, anchor.height() + 6))
        max_w = max(280, host.width() - 32)
        w = min(max_w, max(min(460, max_w), min(680, anchor.width() + 60)))
        hist_w = 0
        if not self.history_bar.isHidden():
            if self.history_bar.layout() is not None:
                self.history_bar.layout().activate()
            self.history_bar.updateGeometry()
            hist_w = max(
                self.history_bar.sizeHint().width(),
                self.history_bar.minimumSizeHint().width(),
                int(getattr(self, "_history_bar_needed_w", 0) or 0),
            ) + 36
        res_w = 0
        if not self._resume_box.isHidden():
            if self._resume_box.layout() is not None:
                self._resume_box.layout().activate()
            self._resume_box.updateGeometry()
            res_w = max(
                self._resume_box.sizeHint().width(),
                self._resume_box.minimumSizeHint().width(),
                int(getattr(self, "_resume_bar_needed_w", 0) or 0),
            ) + 36
        if self.layout() is not None:
            self.layout().activate()
        self.adjustSize()
        sh = self.sizeHint()
        w = min(max_w, max(w, min(max(sh.width(), hist_w, res_w), max_w)))
        max_h = max(112, host.height() - 24)
        h = min(max_h, max(112, sh.height()))
        x = max(16, min(pos.x(), max(16, host.width() - w - 16)))
        y = max(8, min(pos.y(), max(8, host.height() - h - 12)))
        self.setGeometry(x, y, w, h)

    def dismiss(self) -> None:
        if not _qt_valid(self):
            return
        self._probe_gen += 1
        pw = self._probe_worker
        if pw is not None:
            self._probe_worker = None
            try:
                from ..qthreads import disconnect_all, release

                pw.cancel()
                disconnect_all(pw.done)
                release(pw)
            except Exception:
                pass
        if self._watching and QApplication.instance() is not None:
            QApplication.instance().removeEventFilter(self)
            self._watching = False
        if motion_enabled(self) and self.isVisible():
            cur = self.geometry()
            end_r = QRect(cur.x(), max(40, cur.y() - 8), cur.width(), cur.height())

            def _hide_self() -> None:
                if _qt_valid(self):
                    self.hide()

            animate_property(self, b"geometry", cur, end_r, duration=110, curve=QEasingCurve.InCubic, on_finished=_hide_self)
        else:
            stop_animations_for(self)
            self.hide()

    def closeEvent(self, event) -> None:  # noqa: N802
        stop_animations_for(self)
        super().closeEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if studio_theme.is_dark and self.width() > 36:
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)
            hi_base = QColor(studio_theme.token("text"))
            hi_zero = QColor(hi_base)
            hi_zero.setAlpha(0)
            hi_mid = QColor(hi_base)
            hi_mid.setAlpha(28)
            hi = QLinearGradient(14.0, 0.0, float(self.width()) - 14.0, 0.0)
            hi.setColorAt(0.0, hi_zero)
            hi.setColorAt(0.5, hi_mid)
            hi.setColorAt(1.0, hi_zero)
            p.setPen(QPen(hi, 1.0))
            p.drawLine(QPointF(14.0, 1.0), QPointF(float(self.width()) - 14.0, 1.0))
            p.end()

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        if ev.type() == QEvent.MouseButtonPress and self.isVisible() and isinstance(obj, QWidget):
            eff_anchor = self._effective_anchor()
            in_anchor = eff_anchor is not None and (obj is eff_anchor or eff_anchor.isAncestorOf(obj))
            in_base = _qt_valid(self._anchor) and (obj is self._anchor or self._anchor.isAncestorOf(obj))
            in_extra = any(
                _qt_valid(ea) and (obj is ea or ea.isAncestorOf(obj))
                for ea in self._extra_anchors
            )
            if not (obj is self or self.isAncestorOf(obj) or in_anchor or in_base or in_extra):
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
        ("music", "音乐", "music", "多平台聚合搜索与多档音质本地下载", "Ctrl+Shift+3"),
        ("grab", "采集", "download", "链接采集、搜索和传输", "Ctrl+Shift+4"),
        ("ebook", "电子书", "book", "在线阅读、离线书架与多格式导出", "Ctrl+Shift+5"),
    )

    def __init__(self, host: QWidget, anchor: QWidget):
        super().__init__(host)
        self.setObjectName("studioWorkspacePopover")
        self.setAccessibleName("切换工作区菜单")
        self.setFocusPolicy(Qt.StrongFocus)
        attach_elevation(self, blur=28, y_offset=8, alpha=110)
        self._anchor = anchor
        self._watching = False
        self._active_ws = "cinema"
        self._ws_order: list[str] = [m[0] for m in self._MODULES]
        self._item_btns: dict[str, QPushButton] = {}
        self._item_labels: dict[str, tuple[QLabel, QLabel, QLabel]] = {}
        self._dot_lbls: dict[str, tuple[QLabel, str]] = {}
        self._check_lbls: dict[str, QLabel] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(6)
        self._root_lay = root

        hdr = QLabel("切换工作区", self)
        hdr.setProperty("role", "muted")
        hdr.setContentsMargins(6, 2, 6, 2)
        self._hdr_lbl = hdr
        root.addWidget(hdr)

        prev_btn: QPushButton | None = None
        for ws_id, title, icon_key, desc, shortcut in self._MODULES:
            btn = _WorkspaceItemButton(self)
            btn.setObjectName("studioWorkspaceItem")
            btn.setFocusPolicy(Qt.StrongFocus)
            btn.setAccessibleName(f"切换到{title}工作区，{desc}")
            btn.setCursor(Qt.PointingHandCursor)
            btn.setMinimumHeight(56)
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
            txt_col.setSpacing(2)
            top_line = QHBoxLayout()
            top_line.setContentsMargins(0, 0, 0, 0)
            top_line.setSpacing(6)
            t_lbl = QLabel(title, btn)
            t_lbl.setProperty("role", "section")
            t_lbl.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            sc_lbl = QLabel(format_shortcut_display(shortcut), btn)
            sc_lbl.setFont(_scaled_mono_font(self, 0.84))
            sc_lbl.setProperty("role", "muted")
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
            if prev_btn is not None:
                QWidget.setTabOrder(prev_btn, btn)
            prev_btn = btn
            self._item_btns[ws_id] = btn
            self._item_labels[ws_id] = (t_lbl, d_lbl, sc_lbl)
            self._check_lbls[ws_id] = chk

        self._applied_theme_sig: tuple | None = None
        self._metrics_sig: tuple | None = None
        self._theme_dirty = True
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme(force=True)
        self.hide()

    def apply_theme(self, *, force: bool = False) -> None:
        if not _qt_valid(self):
            return
        if not force and not self.isVisible() and self._applied_theme_sig is not None:
            self._theme_dirty = True
            return
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        theme_sig = (dpr, _theme_state_sig(), self._active_ws, _ui_font_sig(self))
        if not force and not self._theme_dirty and theme_sig == self._applied_theme_sig:
            return
        card_hex = studio_theme.token("card")
        sel_hex = studio_theme.token("sel")
        text_fg = _ensure_contrast(studio_theme.token("text"), card_hex)
        muted_card = _ensure_contrast(studio_theme.token("muted"), card_hex, fallback_hex=text_fg)
        text_sel = _ensure_contrast(studio_theme.token("text"), sel_hex)
        muted_sel = _ensure_contrast(studio_theme.token("muted"), sel_hex, fallback_hex=text_sel)

        _set_qss_if_changed(self._hdr_lbl, f"color: {muted_card}; background: transparent; font-weight: 600;")
        sc_font = _scaled_mono_font(self, 0.84)
        for ws_id, (t_lbl, d_lbl, sc_lbl) in self._item_labels.items():
            active = ws_id == self._active_ws
            tfg = text_sel if active else text_fg
            mfg = muted_sel if active else muted_card
            sc_lbl.setFont(sc_font)
            _set_qss_if_changed(t_lbl, f"color: {tfg}; background: transparent;")
            _set_qss_if_changed(d_lbl, f"color: {mfg}; background: transparent;")
            _set_qss_if_changed(sc_lbl, f"color: {mfg}; background: transparent;")

        self._applied_theme_sig = theme_sig
        self._theme_dirty = False
        self._sync_metrics_layout()
        self._refresh_checks()
        if self.isVisible():
            self.place()
        self.update()

    def _sync_metrics_layout(self) -> None:
        if not _qt_valid(self):
            return
        for t_lbl, d_lbl, sc_lbl in self._item_labels.values():
            t_lbl.ensurePolished()
            d_lbl.ensurePolished()
            sc_lbl.ensurePolished()
        width_bucket = max(0, int(self.width()) // 64)
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        lbl_font_sig = tuple(
            (
                round(float(t_lbl.font().pointSizeF()), 2),
                round(float(d_lbl.font().pointSizeF()), 2),
                round(float(sc_lbl.font().pointSizeF()), 2),
            )
            for t_lbl, d_lbl, sc_lbl in self._item_labels.values()
        )
        sig = (width_bucket, dpr, _theme_state_sig(), (lbl_font_sig, _ui_font_sig(self)))
        if sig == self._metrics_sig:
            return
        hdr_h = _measure_text_height(self._hdr_lbl.font(), "切换工作区Agqy")
        self._hdr_lbl.setMinimumHeight(hdr_h + 6)
        for ws_id, btn in self._item_btns.items():
            t_lbl, d_lbl, sc_lbl = self._item_labels[ws_id]
            t_h = _measure_text_height(t_lbl.font(), t_lbl.text())
            d_h = _measure_text_height(d_lbl.font(), d_lbl.text())
            sc_h = _measure_text_height(sc_lbl.font(), sc_lbl.text())
            row1_h = max(t_h, sc_h)
            t_lbl.setMinimumHeight(row1_h + 2)
            sc_lbl.setMinimumHeight(row1_h + 2)
            d_lbl.setMinimumHeight(d_h + 2)
            item_h = max(56, row1_h + d_h + 22)
            btn.setFixedHeight(item_h)
        self._metrics_sig = sig

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        et = event.type()
        dpr_ev = getattr(QEvent, "DevicePixelRatioChange", None)
        if et in (QEvent.FontChange, QEvent.ApplicationFontChange, QEvent.StyleChange) or (dpr_ev is not None and et == dpr_ev):
            if not self.isVisible():
                self._theme_dirty = True
                self._metrics_sig = None
                return
            self._sync_metrics_layout()
            self.place()

    def _choose(self, ws_id: str) -> None:
        self.dismiss()
        self.workspace_selected.emit(ws_id)

    def set_active_workspace(self, ws_id: str) -> None:
        if ws_id == self._active_ws and not self._theme_dirty:
            return
        self._active_ws = ws_id
        for k, btn in self._item_btns.items():
            want = k == ws_id
            if bool(btn.property("active")) != want:
                btn.setProperty("active", want)
                btn.style().unpolish(btn)
                btn.style().polish(btn)
        if self.isVisible():
            self.apply_theme(force=True)
        else:
            self._theme_dirty = True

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
        if not _qt_valid(host) or not _qt_valid(self._anchor):
            return
        if self._anchor.isVisible():
            pos = self._anchor.mapTo(host, QPoint(0, self._anchor.height() + 6))
        else:
            anchor_parent = self._anchor.parentWidget()
            if _qt_valid(anchor_parent) and anchor_parent.isVisible():
                pos = anchor_parent.mapTo(host, QPoint(12, anchor_parent.height() + 6))
            else:
                pos = QPoint(12, 54)
        max_w = max(280, host.width() - 24)
        w = min(464, max(min(380, max_w), max_w))
        w = min(w, max_w)
        self.adjustSize()
        max_h = max(154, host.height() - 20)
        h = min(max_h, max(154, self.sizeHint().height()))
        x = max(12, min(pos.x(), max(12, host.width() - w - 12)))
        y = max(8, min(pos.y(), max(8, host.height() - h - 12)))
        self.setGeometry(x, y, w, h)

    def popup(self) -> None:
        self.ensurePolished()
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        want_sig = (dpr, _theme_state_sig(), self._active_ws, _ui_font_sig(self))
        if self._theme_dirty or want_sig != self._applied_theme_sig:
            self.apply_theme(force=True)
        self._sync_metrics_layout()
        self.place()
        self.show()
        self.raise_()
        if not self._watching and QApplication.instance() is not None:
            QApplication.instance().installEventFilter(self)
            self._watching = True
        cur_btn = self._item_btns.get(self._active_ws)
        if cur_btn is not None and _qt_valid(cur_btn):
            cur_btn.setFocus(Qt.OtherFocusReason)
        self.visibility_changed.emit(True)

    def _move_focus(self, step: int) -> None:
        if not self._ws_order:
            return
        fw = QApplication.focusWidget()
        cur_idx = 0
        for idx, ws_id in enumerate(self._ws_order):
            if self._item_btns.get(ws_id) is fw:
                cur_idx = idx
                break
        else:
            if self._active_ws in self._ws_order:
                cur_idx = self._ws_order.index(self._active_ws)
        nxt = self._item_btns.get(self._ws_order[(cur_idx + step) % len(self._ws_order)])
        if nxt is not None and _qt_valid(nxt):
            nxt.setFocus(Qt.TabFocusReason)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        if key == Qt.Key_Escape:
            self.dismiss()
            event.accept()
            return
        if key == Qt.Key_Down:
            self._move_focus(1)
            event.accept()
            return
        if key == Qt.Key_Up:
            self._move_focus(-1)
            event.accept()
            return
        if key in (Qt.Key_Return, Qt.Key_Enter):
            fw = QApplication.focusWidget()
            for ws_id, btn in self._item_btns.items():
                if btn is fw:
                    self._choose(ws_id)
                    event.accept()
                    return
        super().keyPressEvent(event)

    def dismiss(self) -> None:
        was_vis = self.isVisible()
        if self._watching and QApplication.instance() is not None:
            QApplication.instance().removeEventFilter(self)
            self._watching = False
        stop_animations_for(self)
        self.hide()
        if was_vis:
            self.visibility_changed.emit(False)

    def closeEvent(self, event) -> None:  # noqa: N802
        stop_animations_for(self)
        super().closeEvent(event)

    def toggle(self) -> None:
        if self.isVisible():
            self.dismiss()
        else:
            self.popup()

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        if ev.type() == QEvent.MouseButtonPress and self.isVisible() and isinstance(obj, QWidget):
            in_anchor = (
                _qt_valid(self._anchor)
                and not self._anchor.isHidden()
                and (obj is self._anchor or self._anchor.isAncestorOf(obj))
            )
            if not (obj is self or self.isAncestorOf(obj) or in_anchor):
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
    resume_requested = Signal(object)

    def __init__(self, host_obj, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("studioTopBar")
        self.setAccessibleName("顶部命令与导航栏")
        self.setFixedHeight(48)
        self._host = host_obj
        self._compact = False
        self._frameless = False
        self._maximized = False
        self._active_workspace = "cinema"
        self._bridge_port = 0
        self._nav_rail_visible = True
        self._resume_hub: GlobalResumeHub | None = None
        self._resume_entries: list[ResumeEntry] = []
        self._music_download_entry: ResumeEntry | None = None
        # Legacy compatibility flag: Music Player retired in v1.2.5+; stays False.
        self._music_playing: bool = False

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 7, 10, 7)
        lay.setSpacing(6)
        self._root_lay = lay

        # Left brand & collapse trigger
        self.rail_btn = QPushButton(self)
        self.rail_btn.setProperty("tier", "ghost")
        self.rail_btn.setFocusPolicy(Qt.StrongFocus)
        self.rail_btn.setAccessibleName("折叠或展开导航栏")
        self.rail_btn.setFixedSize(32, 32)
        self.rail_btn.setCursor(Qt.PointingHandCursor)
        self.rail_btn.setToolTip("折叠 / 展开导航栏")
        self.rail_btn.clicked.connect(self.toggle_rail_clicked)
        lay.addWidget(self.rail_btn, 0, Qt.AlignVCenter)

        # Clickable Workspace Switcher Button (replaces static brand mark)
        self.workspace_btn = QPushButton(self)
        self.workspace_btn.setObjectName("studioWorkspaceBtn")
        self.workspace_btn.setCheckable(True)
        self.workspace_btn.setFocusPolicy(Qt.StrongFocus)
        self.workspace_btn.setAccessibleName("切换工作区")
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
        self.workspace_btn.setVisible(not bool(self._nav_rail_visible))
        lay.addWidget(self.workspace_btn, 0, Qt.AlignVCenter)

        ver = QLabel(f"v{__version__}", self)
        ver.setProperty("role", "muted")
        ver.hide()
        self._ver_lbl = ver
        lay.addWidget(ver, 0, Qt.AlignVCenter)
        lay.addSpacing(4)

        # Center Universal Spotlight OmniBar input (visible only in grab workspace to avoid double search bars)
        self.input = QLineEdit(self)
        self.input.setObjectName("studioOmniInput")
        self.input.setFocusPolicy(Qt.StrongFocus)
        self.input.setMinimumWidth(140)
        self.input.setFixedHeight(34)
        self.input.setMaximumWidth(620)
        self.input.setAccessibleName("粘贴下载链接")
        self._search_act = self.input.addAction(studio_theme.icon("search", "muted", 14), QLineEdit.LeadingPosition)
        self.input.returnPressed.connect(self._on_return)
        self._debounce = QTimer(self, singleShot=True, interval=180, timeout=self._emit_analyse)
        self.input.textChanged.connect(lambda _t: self._debounce.start())
        self.input.installEventFilter(self)
        self.input.hide()
        lay.addStretch(1)
        lay.addWidget(self.input, 4, Qt.AlignVCenter)

        cmd_label = format_shortcut_display("Ctrl+K") if sys.platform == "darwin" else "Ctrl K"
        self.cmd_btn = QPushButton(cmd_label, self)
        self.cmd_btn.setObjectName("studioOmniCmdBtn")
        self.cmd_btn.setProperty("pill", True)
        self.cmd_btn.setFocusPolicy(Qt.StrongFocus)
        self.cmd_btn.setAccessibleName("打开命令面板")
        self.cmd_btn.setFont(_scaled_mono_font(self, 0.86))
        self.cmd_btn.setFixedHeight(30)
        self.cmd_btn.setCursor(Qt.PointingHandCursor)
        self.cmd_btn.setToolTip(format_shortcut_display("命令面板（Ctrl+K）"))
        self.cmd_btn.clicked.connect(self.command_palette_clicked)
        lay.addWidget(self.cmd_btn, 0, Qt.AlignVCenter)
        lay.addStretch(1)

        resume_split_lay = QHBoxLayout()
        resume_split_lay.setContentsMargins(0, 0, 0, 0)
        resume_split_lay.setSpacing(0)
        self._resume_split_lay = resume_split_lay

        self.resume_btn = QPushButton("继续上次", self)
        self.resume_btn.setObjectName("studioOmniResumeBtn")
        self.resume_btn.setProperty("pill", True)
        self.resume_btn.setProperty("splitPart", "primary")
        self.resume_btn.setFocusPolicy(Qt.StrongFocus)
        self.resume_btn.setAccessibleName("继续上次进度")
        self.resume_btn.setFixedHeight(30)
        self.resume_btn.setCursor(Qt.PointingHandCursor)
        self.resume_btn.setToolTip("继续上次进度")
        self.resume_btn.clicked.connect(self._on_resume_btn_clicked)
        self.resume_btn.hide()
        resume_split_lay.addWidget(self.resume_btn, 0, Qt.AlignVCenter)

        self.resume_menu_btn = QPushButton("", self)
        self.resume_menu_btn.setObjectName("studioOmniResumeMenuBtn")
        self.resume_menu_btn.setProperty("pill", True)
        self.resume_menu_btn.setProperty("splitPart", "menu")
        self.resume_menu_btn.setFocusPolicy(Qt.StrongFocus)
        self.resume_menu_btn.setAccessibleName("展开最近进度列表")
        self.resume_menu_btn.setFixedSize(24, 30)
        self.resume_menu_btn.setCursor(Qt.PointingHandCursor)
        self.resume_menu_btn.setToolTip("查看全部最近记录")
        self.resume_menu_btn.clicked.connect(self._on_resume_menu_btn_clicked)
        self.resume_menu_btn.hide()
        resume_split_lay.addWidget(self.resume_menu_btn, 0, Qt.AlignVCenter)
        lay.addLayout(resume_split_lay)

        self.bridge_btn = QPushButton("伴侣", self)
        self.bridge_btn.setProperty("pill", True)
        self.bridge_btn.setProperty("bridge", "active")
        self.bridge_btn.setFocusPolicy(Qt.StrongFocus)
        self.bridge_btn.setAccessibleName("浏览器桥接状态")
        self.bridge_btn.setFixedHeight(30)
        self.bridge_btn.setCursor(Qt.PointingHandCursor)
        self.bridge_btn.setToolTip("浏览器桥接运行中")
        self.bridge_btn.clicked.connect(self.bridge_clicked)
        self.bridge_btn.hide()
        lay.addWidget(self.bridge_btn, 0, Qt.AlignVCenter)

        # Right status & controls (uniform baseline; status capsules auto-hidden when idle / 0 unread)
        self.speed_btn = QPushButton("空闲", self)
        self.speed_btn.setProperty("pill", True)
        self.speed_btn.setFocusPolicy(Qt.StrongFocus)
        self.speed_btn.setAccessibleName("当前下载速度与队列控制")
        self.speed_btn.setFont(_scaled_mono_font(self, 0.90))
        self.speed_btn.setFixedHeight(30)
        self.speed_btn.setCursor(Qt.PointingHandCursor)
        self.speed_btn.clicked.connect(self.pause_clicked)
        self.speed_btn.hide()
        lay.addWidget(self.speed_btn, 0, Qt.AlignVCenter)

        self.notify_btn = QPushButton("", self)
        self.notify_btn.setProperty("pill", True)
        self.notify_btn.setFocusPolicy(Qt.StrongFocus)
        self.notify_btn.setAccessibleName("通知与异常中心")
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
        self.mini_btn.setFocusPolicy(Qt.StrongFocus)
        self.mini_btn.setAccessibleName("切换下载浮条")
        self.mini_btn.setFixedSize(30, 30)
        self.mini_btn.setCursor(Qt.PointingHandCursor)
        self.mini_btn.setToolTip("切换下载浮条")
        self.mini_btn.clicked.connect(self.mini_pill_clicked)
        tools_lay.addWidget(self.mini_btn)

        self.help_btn = QPushButton(self)
        self.help_btn.setProperty("tier", "ghost")
        self.help_btn.setFocusPolicy(Qt.StrongFocus)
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
        self.theme_btn.setFocusPolicy(Qt.StrongFocus)
        self.theme_btn.setAccessibleName("切换主题")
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
        self.win_min_btn.setFocusPolicy(Qt.StrongFocus)
        self.win_min_btn.setAccessibleName("最小化窗口")
        self.win_min_btn.setFixedSize(34, 30)
        self.win_min_btn.setToolTip("最小化")
        self.win_min_btn.clicked.connect(self.win_minimize_clicked)
        self.win_min_btn.hide()
        win_lay.addWidget(self.win_min_btn)

        self.win_max_btn = QPushButton(self._win_ctrl_box)
        self.win_max_btn.setProperty("tier", "win")
        self.win_max_btn.setFocusPolicy(Qt.StrongFocus)
        self.win_max_btn.setAccessibleName("最大化或还原窗口")
        self.win_max_btn.setFixedSize(34, 30)
        self.win_max_btn.setToolTip("最大化 / 还原")
        self.win_max_btn.clicked.connect(self.win_maximize_clicked)
        self.win_max_btn.hide()
        win_lay.addWidget(self.win_max_btn)

        self.win_close_btn = QPushButton(self._win_ctrl_box)
        self.win_close_btn.setProperty("tier", "win_close")
        self.win_close_btn.setFocusPolicy(Qt.StrongFocus)
        self.win_close_btn.setAccessibleName("关闭窗口")
        self.win_close_btn.setFixedSize(36, 30)
        self.win_close_btn.setToolTip("关闭窗口")
        self.win_close_btn.clicked.connect(self.win_close_clicked)
        self.win_close_btn.hide()
        win_lay.addWidget(self.win_close_btn)
        self._win_ctrl_box.hide()
        lay.addWidget(self._win_ctrl_box, 0, Qt.AlignVCenter)

        tab_chain = (
            self.rail_btn,
            self.workspace_btn,
            self.input,
            self.cmd_btn,
            self.resume_btn,
            self.resume_menu_btn,
            self.bridge_btn,
            self.speed_btn,
            self.notify_btn,
            self.mini_btn,
            self.help_btn,
            self.theme_btn,
            self.win_min_btn,
            self.win_max_btn,
            self.win_close_btn,
        )
        for a, b in zip(tab_chain, tab_chain[1:]):
            QWidget.setTabOrder(a, b)

        self.popover: IntentPopover | None = None
        self._applied_theme_sig: tuple | None = None
        self._metrics_sig: tuple | None = None
        self._metrics_style_sig: tuple | None = None
        self._brand_font_cached: QFont | None = None
        self._pill_px_cached: int = 10
        self._workspace_mode_applied: str | None = None
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def apply_theme(self) -> None:
        if not _qt_valid(self):
            return
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        theme_sig = (dpr, _theme_state_sig(), _ui_font_sig(self))
        if theme_sig == self._applied_theme_sig:
            return
        surf_hex = studio_theme.token("surface")
        input_hex = studio_theme.token("input")
        card_hex = studio_theme.token("card")
        card2_hex = studio_theme.token("card2")
        hover_hex = studio_theme.token("hover")
        border_hex = studio_theme.token("border")
        border_strong = studio_theme.token("border_strong")
        accent_hex = studio_theme.token("accent")

        surf_text = _ensure_contrast(studio_theme.token("text"), surf_hex)
        surf_muted = _ensure_contrast(studio_theme.token("muted"), surf_hex, fallback_hex=surf_text)
        inp_text = _ensure_contrast(studio_theme.token("text"), input_hex)
        inp_ph = _ensure_contrast(studio_theme.token("muted"), input_hex, fallback_hex=inp_text)
        bridge_text = _ensure_contrast(studio_theme.token("text"), card2_hex)

        _set_qss_if_changed(self._ver_lbl, f"color: {surf_muted}; background: transparent;")

        inp_pal = self.input.palette()
        inp_pal.setColor(QPalette.Text, QColor(inp_text))
        inp_pal.setColor(QPalette.PlaceholderText, QColor(inp_ph))
        inp_pal.setColor(QPalette.Base, QColor(input_hex))
        self.input.setPalette(inp_pal)

        self._applied_theme_sig = theme_sig
        self._sync_metrics_layout(
            surf_text=surf_text,
            surf_muted=surf_muted,
            inp_text=inp_text,
            input_hex=input_hex,
            card_hex=card_hex,
            card2_hex=card2_hex,
            bridge_text=bridge_text,
            hover_hex=hover_hex,
            border_hex=border_hex,
            border_strong=border_strong,
            accent_hex=accent_hex,
        )
        self._refresh_icons()
        if self.popover is not None and _qt_valid(self.popover):
            self.popover.apply_theme()
        self.update()

    def _sync_metrics_layout(
        self,
        *,
        surf_text: str | None = None,
        surf_muted: str | None = None,
        inp_text: str | None = None,
        input_hex: str | None = None,
        card_hex: str | None = None,
        card2_hex: str | None = None,
        bridge_text: str | None = None,
        hover_hex: str | None = None,
        border_hex: str | None = None,
        border_strong: str | None = None,
        accent_hex: str | None = None,
    ) -> None:
        if not _qt_valid(self):
            return
        width_bucket = max(0, int(self.width()) // 64)
        dpr = round(float(self.devicePixelRatioF() or 1.0), 2)
        theme_key = _theme_state_sig()
        font_sig = _ui_font_sig(self)
        mode = (
            self._active_workspace,
            bool(self._nav_rail_visible),
            bool(self._compact),
            self._brand_title.text(),
            self.cmd_btn.text().strip(),
        )
        full_sig = (width_bucket, dpr, theme_key, mode, font_sig)
        if full_sig == self._metrics_sig:
            return

        style_sig = (dpr, theme_key, font_sig)
        if style_sig == self._metrics_style_sig and self._brand_font_cached is not None:
            ws_min_w = max(84, QFontMetrics(self._brand_font_cached).horizontalAdvance(self._brand_title.text() or "电子书") + 50)
            if not self._nav_rail_visible:
                ws_min_w = max(112, ws_min_w + 18)
            if self.workspace_btn.minimumWidth() != ws_min_w:
                self.workspace_btn.setMinimumWidth(ws_min_w)
            cmd_fm = QFontMetrics(self.cmd_btn.font())
            cmd_txt = self.cmd_btn.text().strip() or "Ctrl K"
            cmd_w = max(cmd_fm.horizontalAdvance(cmd_txt), cmd_fm.boundingRect(cmd_txt).width()) + 2 * self._pill_px_cached + 6
            if self.cmd_btn.minimumWidth() != cmd_w:
                self.cmd_btn.setMinimumWidth(cmd_w)
            self._metrics_sig = full_sig
            return

        surf_hex = studio_theme.token("surface")
        s_txt = surf_text or _ensure_contrast(studio_theme.token("text"), surf_hex)
        s_mut = surf_muted or _ensure_contrast(studio_theme.token("muted"), surf_hex, fallback_hex=s_txt)
        i_bg = input_hex or studio_theme.token("input")
        i_txt = inp_text or _ensure_contrast(studio_theme.token("text"), i_bg)
        c_bg = card_hex or studio_theme.token("card")
        c2_bg = card2_hex or studio_theme.token("card2")
        b_txt = bridge_text or _ensure_contrast(studio_theme.token("text"), c2_bg)
        hov = hover_hex or studio_theme.token("hover")
        brd = border_hex or studio_theme.token("border")
        brd_s = border_strong or studio_theme.token("border_strong")
        acc = accent_hex or studio_theme.token("accent")

        self.cmd_btn.setFont(_scaled_mono_font(self, 0.86))
        self.speed_btn.setFont(_scaled_mono_font(self, 0.90))

        app = QApplication.instance()
        ui_font = QFont(app.font()) if isinstance(app, QApplication) else QFont(self.font())
        self.resume_btn.setFont(ui_font)
        self.bridge_btn.setFont(ui_font)
        self.notify_btn.setFont(ui_font)
        scale_k = max(85, min(130, int(getattr(studio_theme, "scale_pct", 100) or 100))) / 100.0
        base_pt = ui_font.pointSizeF() if ui_font.pointSizeF() > 0 else round(9.5 * scale_k, 2)
        input_pt = round(max(9.8 * scale_k, base_pt * 1.03), 1)
        input_font = QFont(ui_font)
        input_font.setPointSizeF(input_pt)
        self.input.setFont(input_font)

        brand_pt = round(max(10.6 * scale_k, base_pt * 1.11), 1)
        brand_font = QFont(ui_font)
        brand_font.setPointSizeF(brand_pt)
        brand_font.setWeight(QFont.Weight.Bold)
        self._brand_title.setFont(brand_font)
        _set_qss_if_changed(
            self._brand_title,
            f"color: {s_txt}; background: transparent; font-size: {brand_pt}pt; font-weight: 700;",
        )

        input_th = max(
            _measure_text_height(input_font, "粘贴下载链接中文Agqy0123"),
            _measure_text_height(self.input.font(), "粘贴下载链接中文Agqy0123"),
        )
        input_pv = max(2, round(input_th * 0.14))
        input_h = max(34, input_th + 2 * input_pv + 6)
        input_rad = min(20, input_h // 2)
        self.input.setFixedHeight(input_h)
        _set_qss_if_changed(
            self.input,
            f"QLineEdit#studioOmniInput {{ background: {i_bg}; color: {i_txt}; border: 1px solid {brd_s}; "
            f"border-radius: {input_rad}px; padding: {input_pv}px 14px; font-size: {input_pt}pt; }}"
            f"QLineEdit#studioOmniInput:hover {{ border-color: {brd_s}; }}"
            f"QLineEdit#studioOmniInput:focus {{ background: {c_bg}; border: 1.5px solid {acc}; }}",
        )

        title_th = max(
            _measure_text_height(brand_font, "电子书影院Agqy"),
            _measure_text_height(self._brand_title.font(), "电子书影院Agqy"),
        )
        self._brand_title.setFixedHeight(title_th + 2)
        ws_h = max(34, title_th + 12)
        self.workspace_btn.setFixedHeight(ws_h)
        ws_min_w = max(84, QFontMetrics(brand_font).horizontalAdvance(self._brand_title.text() or "电子书") + 50)
        if not self._nav_rail_visible:
            ws_min_w = max(112, ws_min_w + 18)
        self.workspace_btn.setMinimumWidth(ws_min_w)

        pill_th = max(
            _measure_text_height(self.speed_btn.font(), "↓ 999.9 MB/s 队列已暂停Agqy"),
            _measure_text_height(self.cmd_btn.font(), "Ctrl K"),
            _measure_text_height(self.bridge_btn.font(), "伴侣"),
            _measure_text_height(self.resume_btn.font(), "继续上次进度Agqy"),
        )
        pill_py = max(3, studio_theme.metric("pill_py"))
        pill_px = max(10, studio_theme.metric("pill_px"))
        pill_h = max(30, pill_th + 2 * pill_py + 6)
        pill_rad = min(18, pill_h // 2)
        hov_txt = _ensure_contrast(studio_theme.token("text"), hov)
        res_fg = _ensure_contrast(studio_theme.token("text"), c2_bg)
        pill_qss = (
            f"QPushButton {{ background: transparent; color: {s_mut}; border: 1px solid {brd}; "
            f"border-radius: {pill_rad}px; padding: {pill_py}px {pill_px}px; font-weight: 500; }}"
            f"QPushButton:hover {{ background: {hov}; color: {hov_txt}; border-color: {brd_s}; }}"
            f"QPushButton:focus {{ border: 1.5px solid {acc}; color: {hov_txt}; }}"
        )
        resume_primary_qss = (
            f"QPushButton#studioOmniResumeBtn {{ background: {c2_bg}; color: {res_fg}; "
            f"border: 1px solid {brd_s}; border-right: none; "
            f"border-top-left-radius: {pill_rad}px; border-bottom-left-radius: {pill_rad}px; "
            f"border-top-right-radius: 0px; border-bottom-right-radius: 0px; "
            f"padding: {pill_py}px {max(7, pill_px - 2)}px {pill_py}px {pill_px}px; font-weight: 500; }}"
            f"QPushButton#studioOmniResumeBtn:hover {{ background: {hov}; color: {hov_txt}; border-color: {acc}; }}"
            f"QPushButton#studioOmniResumeBtn:focus {{ background: {c2_bg}; color: {res_fg}; border: 1.5px solid {acc}; }}"
        )
        resume_menu_qss = (
            f"QPushButton#studioOmniResumeMenuBtn {{ background: {c2_bg}; color: {res_fg}; "
            f"border: 1px solid {brd_s}; "
            f"border-top-left-radius: 0px; border-bottom-left-radius: 0px; "
            f"border-top-right-radius: {pill_rad}px; border-bottom-right-radius: {pill_rad}px; "
            f"padding: {pill_py}px 4px; font-weight: 500; }}"
            f"QPushButton#studioOmniResumeMenuBtn:hover {{ background: {hov}; color: {hov_txt}; border-color: {acc}; }}"
            f"QPushButton#studioOmniResumeMenuBtn:focus {{ background: {c2_bg}; color: {res_fg}; border: 1.5px solid {acc}; }}"
        )
        bridge_qss = (
            f"QPushButton {{ background: {c2_bg}; color: {b_txt}; border: 1px solid {brd_s}; "
            f"border-radius: {pill_rad}px; padding: {pill_py}px {pill_px}px; font-weight: 600; }}"
            f"QPushButton:hover {{ border-color: {acc}; color: {s_txt}; }}"
            f"QPushButton:focus {{ border: 1.5px solid {acc}; }}"
        )
        for pb in (self.cmd_btn, self.speed_btn, self.notify_btn):
            pb.setFixedHeight(pill_h)
            _set_qss_if_changed(pb, pill_qss)
        cmd_fm = QFontMetrics(self.cmd_btn.font())
        cmd_txt = self.cmd_btn.text().strip() or "Ctrl K"
        cmd_w = max(cmd_fm.horizontalAdvance(cmd_txt), cmd_fm.boundingRect(cmd_txt).width()) + 2 * pill_px + 6
        self.cmd_btn.setMinimumWidth(cmd_w)

        res_icon_sz = max(13, min(18, round(pill_h * 0.44)))
        self.resume_btn.setFixedHeight(pill_h)
        self.resume_btn.setIconSize(QSize(res_icon_sz, res_icon_sz))
        _set_qss_if_changed(self.resume_btn, resume_primary_qss)

        menu_w = max(24, min(34, round(pill_h * 0.78)))
        menu_icon_sz = max(12, min(16, round(pill_h * 0.38)))
        self.resume_menu_btn.setFixedSize(menu_w, pill_h)
        self.resume_menu_btn.setIconSize(QSize(menu_icon_sz, menu_icon_sz))
        _set_qss_if_changed(self.resume_menu_btn, resume_menu_qss)

        self.bridge_btn.setFixedHeight(pill_h)
        _set_qss_if_changed(self.bridge_btn, bridge_qss)

        icon_h = max(30, min(40, pill_h))
        rail_sz = max(32, icon_h)
        self.rail_btn.setFixedSize(rail_sz, rail_sz)
        for tb in (self.mini_btn, self.help_btn, self.theme_btn):
            tb.setFixedSize(icon_h, icon_h)
        self.win_min_btn.setFixedSize(max(34, icon_h + 2), icon_h)
        self.win_max_btn.setFixedSize(max(34, icon_h + 2), icon_h)
        self.win_close_btn.setFixedSize(max(36, icon_h + 4), icon_h)

        bar_h = max(48, max(input_h, ws_h, pill_h, rail_sz) + 14)
        if self.height() != bar_h:
            self.setFixedHeight(bar_h)
        self._brand_font_cached = brand_font
        self._pill_px_cached = pill_px
        self._metrics_style_sig = style_sig
        self._metrics_sig = full_sig

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        et = event.type()
        dpr_ev = getattr(QEvent, "DevicePixelRatioChange", None)
        if et in (QEvent.FontChange, QEvent.ApplicationFontChange, QEvent.StyleChange) or (dpr_ev is not None and et == dpr_ev):
            self._sync_metrics_layout()

    def shutdown(self) -> None:
        unbind_fn = getattr(self, "_unbind_theme", None)
        if callable(unbind_fn):
            unbind_fn()
        for tmr in (getattr(self, "_debounce", None), getattr(self, "_help_reset", None)):
            if tmr is not None and _qt_valid(tmr):
                try:
                    tmr.stop()
                except RuntimeError:
                    pass
        stop_animations_for(self)
        if self.popover is not None and _qt_valid(self.popover):
            self.popover._probe_gen += 1
            pw = self.popover._probe_worker
            if pw is not None:
                self.popover._probe_worker = None
                try:
                    from ..qthreads import disconnect_all, release

                    pw.cancel()
                    disconnect_all(pw.done)
                    release(pw)
                except Exception:
                    pass
            stop_animations_for(self.popover)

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
        new_ws = str(ws_id or "cinema")
        if self._workspace_mode_applied == new_ws and self._active_workspace == new_ws:
            if new_ws in ("cinema", "live", "music", "ebook") and self.popover is not None and self.popover.isVisible():
                self.popover.dismiss()
            return
        self._active_workspace = new_ws
        self._workspace_mode_applied = new_ws
        has_logo = hasattr(self, "_brand_logo_pix") and not self._brand_logo_pix.isNull()
        _set_qss_if_changed(self._brand_dot, "background: transparent; border: none;")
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
        self._sync_metrics_layout()

    def set_nav_rail_visible(self, visible: bool) -> None:
        self._nav_rail_visible = bool(visible)
        show_fallback = not self._nav_rail_visible
        if hasattr(self, "workspace_btn"):
            self.workspace_btn.setVisible(show_fallback)
        if hasattr(self, "_brand_chev"):
            self._brand_chev.setVisible(show_fallback)
        self._sync_metrics_layout()
        if show_fallback:
            self._refresh_workspace_chevron(self.workspace_btn.isChecked())
        if self._root_lay is not None:
            self._root_lay.activate()
        self.updateGeometry()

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
        if child is None or child.isHidden():
            return True
        ws_btn = getattr(self, "workspace_btn", None)
        if ws_btn is not None and (child is ws_btn or ws_btn.isAncestorOf(child)):
            return ws_btn.isHidden()
        return isinstance(child, QLabel)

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
            and ev.type() == QEvent.MouseButtonPress
            and getattr(ev, "button", lambda: Qt.NoButton)() == Qt.LeftButton
            and not self.input.text().strip()
            and self.popover is not None
            and self.input.isVisible()
        ):
            entries = self.refresh_resume_suggestions(limit=3, popup=False)
            if entries:
                self.popover.show_resume_suggestions(entries, anchor=self.input)
        if (
            obj is self.input
            and ev.type() == QEvent.KeyPress
            and ev.key() == Qt.Key_Down
            and not self.input.text().strip()
            and self.popover is not None
            and self.input.isVisible()
        ):
            entries = self.refresh_resume_suggestions(limit=3, popup=False)
            if entries and self.popover.show_resume_suggestions(entries, anchor=self.input):
                return True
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
        self.cmd_btn.setVisible(not self._compact)
        self._sync_resume_btn_copy()
        self.refresh_status()

    def set_resume_hub(self, hub: GlobalResumeHub | None) -> None:
        self._resume_hub = hub

    def resume_entries(self) -> tuple[ResumeEntry, ...]:
        return tuple(self._resume_entries)

    def music_download_shortcut(self) -> ResumeEntry | None:
        return self._music_download_entry

    def resume_chip_buttons(self) -> tuple[QPushButton, ...]:
        if self.popover is not None and _qt_valid(self.popover):
            return self.popover.resume_chip_buttons()
        return ()

    def _merge_resume_entries(self, raw_entries: list[ResumeEntry], *, limit: int) -> list[ResumeEntry]:
        cap = max(1, min(_MAX_RESUME_CHIPS, int(limit or 3)))
        clean = [
            e
            for e in raw_entries
            if isinstance(e, ResumeEntry) and not is_private_portal_entry(e) and not _is_invalid_resume_entry(e)
        ]
        dl_entry = self._music_download_entry
        if dl_entry is not None and not is_private_portal_entry(dl_entry):
            clean = [e for e in clean if e.workspace != "music"]
            clean.append(dl_entry)
            payload = dl_entry.payload if isinstance(dl_entry.payload, dict) else {}
            dl_is_active = int(payload.get("active") or 0) > 0 or int(payload.get("queued") or 0) > 0
            clean.sort(
                key=lambda e: (
                    0 if (dl_is_active and e is dl_entry) else 1,
                    -float(e.updated_at or 0.0),
                    e.item_id,
                )
            )
        return clean[:cap]

    def _sync_resume_btn_copy(self) -> None:
        valid = [
            e
            for e in self._resume_entries
            if isinstance(e, ResumeEntry) and not is_private_portal_entry(e) and not _is_invalid_resume_entry(e)
        ]
        if len(valid) != len(self._resume_entries):
            self._resume_entries = valid
        if not self._resume_entries:
            self.resume_btn.setProperty("playing", False)
            self.resume_btn.setText("继续上次")
            self.resume_btn.setAccessibleName("继续上次进度")
            self.resume_btn.setToolTip("继续上次进度")
            self.resume_btn.setIcon(studio_theme.icon("play", "accent", 13))
            self.resume_btn.hide()
            self.resume_menu_btn.hide()
            return
        top = self._resume_entries[0]
        clean_title, _sub, _prog = _normalize_resume_display_fields(top)
        clean_title = clean_title or "上次进度"
        short_t = clean_title if len(clean_title) <= 8 else f"{clean_title[:7]}…"
        self.resume_btn.setProperty("playing", False)
        if self._compact:
            btn_txt = "继续上次"
        elif _is_music_download_entry(top):
            payload = top.payload if isinstance(top.payload, dict) else {}
            act = int(payload.get("active") or 0)
            que = int(payload.get("queued") or 0)
            if act > 0:
                btn_txt = f"音乐下载 · {act} 进行"
            elif que > 0:
                btn_txt = f"音乐下载 · {que} 排队"
            else:
                btn_txt = f"音乐下载 · {short_t}"
        else:
            btn_txt = f"继续 · {short_t}"
        self.resume_btn.setText(btn_txt)
        surface_lbl = _resume_surface_label(top)
        tip_prefix = _resume_surface_tip_prefix(top)
        raw_tip = f"{tip_prefix}：{clean_title}"
        self.resume_btn.setAccessibleName(f"继续上次 {surface_lbl} {clean_title}")
        self.resume_btn.setToolTip(raw_tip if len(raw_tip) <= 18 else f"{raw_tip[:17]}…")
        c2_bg = studio_theme.token("card2")
        accent_col = _ensure_contrast(studio_theme.token("accent"), c2_bg, fallback_hex=studio_theme.token("text"))
        chev_col = _ensure_contrast(studio_theme.token("text"), c2_bg)
        self.resume_btn.setIcon(studio_theme.icon(_resume_surface_icon(top), "accent", 13, color_override=accent_col))
        self.resume_menu_btn.setIcon(studio_theme.icon("chevron_down", "muted", 12, color_override=chev_col))
        self.resume_btn.show()
        self.resume_menu_btn.show()

    def set_music_download_queue(
        self,
        *,
        active: int = 0,
        queued: int = 0,
        done: int = 0,
        failed: int = 0,
        speed_bps: float = 0.0,
        recent_title: str = "",
        quality_label: str = "",
        updated_at: float | None = None,
    ) -> ResumeEntry | None:
        """Bind or clear the active/recent Aggregate Music Downloader queue shortcut on OmniBar."""
        if not _qt_valid(self):
            return None
        self._music_playing = False
        entry = _format_music_download_queue_entry(
            active=active,
            queued=queued,
            done=done,
            failed=failed,
            speed_bps=speed_bps,
            recent_title=recent_title,
            quality_label=quality_label,
            updated_at=updated_at,
        )
        self._music_download_entry = entry
        base = [e for e in self._resume_entries if e.item_id != "music:download_queue"]
        if entry is not None:
            cap = max(len(base) + 1, 3)
            self._resume_entries = self._merge_resume_entries(base, limit=min(_MAX_RESUME_CHIPS, cap))
        else:
            self._resume_entries = base[:_MAX_RESUME_CHIPS]
        self._sync_resume_btn_copy()
        if self.popover is not None and _qt_valid(self.popover):
            self.popover.set_resume_entries(self._resume_entries)
        self._sync_metrics_layout()
        return entry

    def clear_music_download_queue(self) -> None:
        """Clear the Music Downloader queue shortcut from OmniBar."""
        self.set_music_download_queue()

    def sync_music_playback_state(
        self,
        *,
        playing: bool = False,
        title: str = "",
        track_id: str = "",
        invalid: bool = False,
    ) -> None:
        """Legacy compatibility hook (Music Player retired in v1.2.5+): never activates playback pills."""
        del playing
        if not _qt_valid(self):
            return
        self._music_playing = False
        clean_title = _sanitize_resume_copy(title)
        raw_title = " ".join(str(title or "").split()).strip()
        tid = str(track_id or "").strip()

        filtered: list[ResumeEntry] = []
        removed_ids: list[str] = []
        for entry in self._resume_entries:
            if not isinstance(entry, ResumeEntry) or is_private_portal_entry(entry) or _is_invalid_resume_entry(entry):
                if isinstance(entry, ResumeEntry) and entry.workspace == "music" and entry.item_id:
                    removed_ids.append(entry.item_id)
                continue
            if invalid and entry.workspace == "music" and not _is_music_download_entry(entry):
                e_title = _sanitize_resume_copy(entry.title)
                matches_id = bool(tid and entry.item_id == tid)
                matches_title = bool(
                    (clean_title and e_title == clean_title)
                    or (raw_title and entry.title.strip() == raw_title)
                )
                if matches_id or matches_title:
                    if entry.item_id:
                        removed_ids.append(entry.item_id)
                    continue
            filtered.append(entry)

        if invalid and (tid or removed_ids):
            hub = self._resume_hub or shared_global_resume_hub()
            for rem_id in set(removed_ids + ([tid] if tid else [])):
                try:
                    hub.remove("music", rem_id)
                except Exception:
                    pass

        self._resume_entries = filtered
        self._sync_resume_btn_copy()
        if self.popover is not None and _qt_valid(self.popover):
            self.popover.set_resume_entries(self._resume_entries)
        self._sync_metrics_layout()

    def _emit_resume_entry(self, entry_obj: object) -> None:
        if (
            isinstance(entry_obj, (ResumeEntry, dict))
            and not is_private_portal_entry(entry_obj)
            and (not isinstance(entry_obj, ResumeEntry) or not _is_invalid_resume_entry(entry_obj))
        ):
            self.resume_requested.emit(entry_obj)

    def _on_resume_btn_clicked(self) -> None:
        if self.popover is not None and _qt_valid(self.popover):
            if self.popover.isVisible() and not self.popover._resume_box.isHidden():
                self.popover.dismiss()
        entries = [
            e
            for e in self._resume_entries
            if isinstance(e, ResumeEntry) and not is_private_portal_entry(e) and not _is_invalid_resume_entry(e)
        ]
        if not entries:
            entries = self.refresh_resume_suggestions(limit=_MAX_RESUME_CHIPS, popup=False)
        if entries:
            self._emit_resume_entry(entries[0])

    def _on_resume_menu_btn_clicked(self) -> None:
        if self.popover is not None and _qt_valid(self.popover):
            if self.popover.isVisible() and not self.popover._resume_box.isHidden():
                self.popover.dismiss()
                return
            if self.show_resume_suggestions(limit=_MAX_RESUME_CHIPS, anchor=self.resume_btn):
                return
        if self._resume_entries:
            self._emit_resume_entry(self._resume_entries[0])

    def refresh_resume_suggestions(self, *, limit: int = 3, popup: bool = False) -> list[ResumeEntry]:
        hub = self._resume_hub or shared_global_resume_hub()
        cap = max(1, min(_MAX_RESUME_CHIPS, int(limit or 3)))
        fetch_n = max(cap, _MAX_RESUME_CHIPS) if self._music_download_entry is not None else cap
        raw = [
            e
            for e in hub.list_recent(limit=fetch_n)
            if isinstance(e, ResumeEntry) and not is_private_portal_entry(e) and not _is_invalid_resume_entry(e)
        ]
        entries = self._merge_resume_entries(raw, limit=cap)
        self._resume_entries = entries
        self._sync_resume_btn_copy()
        if self.popover is not None and _qt_valid(self.popover):
            self.popover.set_resume_entries(entries)
            if popup and entries:
                anchor = self.input if self.input.isVisible() else self.resume_btn
                self.popover.show_resume_suggestions(entries, anchor=anchor)
        self._sync_metrics_layout()
        return list(entries)

    def show_resume_suggestions(
        self,
        *,
        limit: int = _MAX_RESUME_CHIPS,
        anchor: QWidget | None = None,
    ) -> bool:
        entries = self.refresh_resume_suggestions(limit=limit, popup=False)
        if self.popover is not None and _qt_valid(self.popover):
            eff_anchor = anchor if anchor is not None else (self.input if self.input.isVisible() else self.resume_btn)
            return self.popover.show_resume_suggestions(entries, anchor=eff_anchor)
        if entries:
            self._emit_resume_entry(entries[0])
            return True
        return False

    def trigger_resume(self, index: int = 0) -> bool:
        if 0 <= index < len(self._resume_entries):
            entry = self._resume_entries[index]
            if not is_private_portal_entry(entry):
                self._emit_resume_entry(entry)
                return True
        return False

    def set_bridge_status(self, port: int) -> None:
        self._bridge_port = max(0, int(port or 0))
        if self._bridge_port > 0:
            self.bridge_btn.setToolTip(f"桥接端口 {self._bridge_port}")
        self.bridge_btn.hide()

    def attach_popover(self, host_widget: QWidget) -> IntentPopover:
        self.popover = IntentPopover(host_widget, self.input)
        self.popover.set_extra_anchors(self.resume_btn, self.resume_menu_btn)
        self.popover.resume_requested.connect(self._emit_resume_entry)
        if self._resume_entries:
            self.popover.set_resume_entries(self._resume_entries)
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
        if not _qt_valid(self) or self.popover is None or not _qt_valid(self.popover):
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
        has_queue_work = running > 0 or queued > 0
        if paused and has_queue_work:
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
            self.speed_btn.setText("空闲")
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
        if not _qt_valid(self):
            return
        if _qt_valid(self._help_reset):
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
        resume_icon = _resume_surface_icon(self._resume_entries[0]) if self._resume_entries else "play"
        c2_bg = studio_theme.token("card2")
        res_accent = _ensure_contrast(studio_theme.token("accent"), c2_bg, fallback_hex=studio_theme.token("text"))
        res_chev = _ensure_contrast(studio_theme.token("text"), c2_bg)
        self.resume_btn.setIcon(studio_theme.icon(resume_icon, "accent", 13, color_override=res_accent))
        self.resume_menu_btn.setIcon(studio_theme.icon("chevron_down", "muted", 12, color_override=res_chev))
        self.bridge_btn.setIcon(studio_theme.icon("link", "accent", 13))
        self.mini_btn.setIcon(studio_theme.icon("pin", "muted", 14))
        self._set_help_icon(self.help_btn.isDown())
        if hasattr(self, "_search_act"):
            self._search_act.setIcon(studio_theme.icon("search", "muted", 14))
        is_dark = studio_theme.is_dark
        self.theme_btn.setIcon(studio_theme.icon("sun" if is_dark else "moon", "muted", 15))
        self.win_min_btn.setIcon(studio_theme.icon("win_min", "muted", 13))
        self.win_max_btn.setIcon(studio_theme.icon("win_restore" if self._maximized else "win_max", "muted", 13))
        self.win_close_btn.setIcon(studio_theme.icon("win_close", "muted", 13))
        self._win_sep.setObjectName("studioDialogDivider")
        self.refresh_status()
