"""Transfers Hub page: Active Queue (cards + inline recovery), Bulk Batches, Archive & Task Inspector."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import sqlite3
import sys
import time

from PySide6.QtCore import (
    QItemSelection,
    QItemSelectionModel,
    QModelIndex,
    QObject,
    QPoint,
    QPointF,
    QRectF,
    SIGNAL,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QRegion,
    QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyleOptionViewItem,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from ...core import diagnostics as D, platforms as PF
from ...core.platform_groups import ALL_NETDISK_SET
from ...core.scheduler import CANCELED, DONE, FAILED, NEED_LOGIN, NEED_VERIFY, PAUSED, QUEUED, RUNNING, TaskState
from ...core.settings import LOGIN_PLATFORMS
from ...core.task_display import ACTION_STATUSES, label as status_label, platform_text
from ...core.task_results import ResultOwnerRef
from ...core.task_state import format_human_error_hint, is_expired_direct_link_task
from ..login_dialog import LoginBrowser
from ..result_probe_controller import ResultProbeController
from ..result_reveal_controller import ResultRevealController
from ..task_archive import archive_file, archive_record_key, read_archive
from ..task_model import fmt_bytes
from ..task_result_dialog import TaskResultDialog
from .motion import FadeSlideStack, bind_frame_clock, motion_enabled
from .theme import mono_font, platform_accent, studio_theme
from .widgets import (
    EmptyState,
    KpiMetricCard,
    PillSegment,
    StatusBadge,
    StudioCard,
    _bind_theme_changed,
    paint_checkbox_indicator,
    studio_confirm,
    studio_prompt,
)
from .transfers_model import (
    _STATUS_ROLE_MAP as _STATUS_ROLE_MAP,
    PartResumeOutcome as PartResumeOutcome,
    PartResumeSnapshot as PartResumeSnapshot,
    ParsedContentRange as ParsedContentRange,
    RangeResumeVerdict as RangeResumeVerdict,
    SpeedSparkline as SpeedSparkline,
    StudioTaskDelegate as StudioTaskDelegate,
    StudioTransferModel as StudioTransferModel,
    _channel_badge_text as _channel_badge_text,
    _human_task_title as _human_task_title,
    _primary_action_info as _primary_action_info,
    inspect_task_part_resume as inspect_task_part_resume,
    is_expired_cdn_signature_task as is_expired_cdn_signature_task,
    parse_content_range as parse_content_range,
    resume_part_with_verified_range as resume_part_with_verified_range,
    verify_content_range_for_append as verify_content_range_for_append,
)

_log = logging.getLogger("cozone.studio.transfers")


try:
    from .section_kit import is_qt_valid as _is_qt_valid
except ImportError:
    def _is_qt_valid(widget: QObject | None) -> bool:
        if widget is None:
            return False
        try:
            from shiboken6 import isValid

            return bool(isValid(widget))
        except (ImportError, TypeError):
            try:
                _ = widget.objectName()
                return True
            except RuntimeError:
                return False


def _safe_delete_later(obj: object | None) -> None:
    if obj is None:
        return
    if isinstance(obj, QObject) and not _is_qt_valid(obj):
        return
    fn = getattr(obj, "deleteLater", None)
    if callable(fn):
        try:
            fn()
        except RuntimeError:
            _log.debug("延迟释放传输页子控件时对象已销毁", exc_info=True)


from .qt_utils import wcag_ensure_contrast as _qt_wcag_ensure_contrast
from .theme import (
    ensure_wcag_contrast as _theme_ensure_wcag_contrast,
    relative_luminance as _relative_luminance,  # noqa: F401
    wcag_contrast_ratio as _wcag_contrast_ratio,
)


def _alpha_blend_color(fg: QColor | str, alpha_255: int, bg: QColor | str) -> QColor:
    f = fg if isinstance(fg, QColor) else QColor(str(fg))
    b = bg if isinstance(bg, QColor) else QColor(str(bg))
    a = max(0.0, min(1.0, float(alpha_255) / 255.0))
    return QColor(
        int(round(f.red() * a + b.red() * (1.0 - a))),
        int(round(f.green() * a + b.green() * (1.0 - a))),
        int(round(f.blue() * a + b.blue() * (1.0 - a))),
    )


_WCAG_FG_CACHE: dict[tuple[int, str, tuple[str, ...], float], str] = {}


def _ensure_wcag_fg(fg_hex: str, bg_hexes: tuple[str, ...] | list[str], min_ratio: float = 4.5) -> str:
    """Guarantee *fg_hex* achieves >= *min_ratio* WCAG contrast against every background in *bg_hexes*."""
    bgs_tuple = tuple(str(b) for b in bg_hexes if b)
    fg_str = fg_hex.name() if isinstance(fg_hex, QColor) else str(fg_hex)
    if not bgs_tuple:
        return QColor(fg_str).name()
    ratio_f = float(min_ratio)
    delegate_fn = _theme_ensure_wcag_contrast
    cache_key = (id(delegate_fn), fg_str, bgs_tuple, round(ratio_f, 4))
    cached = _WCAG_FG_CACHE.get(cache_key)
    if cached is not None:
        return cached
    out = str(
        _qt_wcag_ensure_contrast(
            fg_str,
            bgs_tuple,
            min_ratio=ratio_f,
            want_qcolor=False,
            theme_fn=delegate_fn,
            ratio_fn=_wcag_contrast_ratio,
        )
    )
    if len(_WCAG_FG_CACHE) >= 512:
        _WCAG_FG_CACHE.clear()
    _WCAG_FG_CACHE[cache_key] = out
    return out


def _format_task_eta(st: TaskState) -> str:
    """Format concise remaining ETA for an active RUNNING task, or '' when indeterminate."""
    if st is None or st.status != RUNNING:
        return ""
    secs: int | None = None
    xfer_eta = getattr(st, "xfer_eta", None)
    if isinstance(xfer_eta, (int, float)) and not isinstance(xfer_eta, bool) and 0 < xfer_eta < 604800:
        secs = int(round(xfer_eta))
    else:
        xfer_tot = float(getattr(st, "xfer_total", 0) or 0)
        xfer_done = float(getattr(st, "xfer_done", 0) or 0)
        xfer_down = float(getattr(st, "xfer_down", 0.0) or 0.0)
        if xfer_tot > xfer_done >= 0 and xfer_down > 0:
            est = (xfer_tot - xfer_done) / xfer_down
            if 0 < est < 604800:
                secs = int(round(est))
        else:
            cur_tot = float(getattr(st, "cur_total", 0) or 0)
            cur_done = float(getattr(st, "cur_done", 0) or 0)
            speed = float(getattr(st, "speed", 0.0) or 0.0)
            if cur_tot > cur_done >= 0 and speed > 0:
                est = (cur_tot - cur_done) / speed
                if 0 < est < 604800:
                    secs = int(round(est))
    if secs is None or secs <= 0:
        return ""
    if secs < 60:
        return f"剩余 {secs}s"
    if secs < 3600:
        return f"剩余 {secs // 60}m {secs % 60:02d}s"
    return f"剩余 {secs // 3600}h {(secs % 3600) // 60:02d}m"


class _IncrementalStudioTransferModel(StudioTransferModel):
    """StudioTransferModel subclass adding O(N) zero-reset in-place diff refresh & ETA tracking."""

    def __init__(self, host_obj, parent=None):
        super().__init__(host_obj, parent)
        self._last_filter_key: str = self._filter
        self._last_search_key: str = self._search
        self._last_order_sig: tuple = ()
        self._in_place_refresh_count: int = 0
        self._full_reset_count: int = 0

    @staticmethod
    def _task_sig(st: TaskState) -> tuple:
        return (
            st.status,
            int(getattr(st, "ok", 0) or 0),
            int(getattr(st, "fail", 0) or 0),
            int(getattr(st, "skip", 0) or 0),
            int(getattr(st, "total", 0) or 0),
            str(getattr(st, "message", "") or ""),
            str(getattr(st, "cur_name", "") or ""),
            int(getattr(st, "cur_done", 0) or 0),
            int(getattr(st, "cur_total", 0) or 0),
            round(float(getattr(st, "speed", 0.0) or 0.0), 1),
            int(getattr(st, "xfer_done", 0) or 0),
            int(getattr(st, "xfer_total", 0) or 0),
            round(float(getattr(st, "xfer_down", 0.0) or 0.0), 1),
            getattr(st, "xfer_eta", None),
            str(getattr(st, "login_problem", "") or ""),
            str(getattr(st, "folder", "") or ""),
            int(getattr(st, "order", 0) or 0),
            str(getattr(st, "error_kind", "") or ""),
            str(getattr(st, "error_reason", "") or ""),
        )

    def _emit_in_place_updates(self, tasks_map: dict[str, TaskState]) -> None:
        prev_sigs = self._row_sigs
        rows = self._rows
        run_start: int | None = None
        for row_idx, st in enumerate(rows):
            tid = st.id
            cur = tasks_map.get(tid)
            if cur is not None and cur is not st:
                rows[row_idx] = cur
                st = cur
            new_sig = self._task_sig(st)
            if prev_sigs.get(tid) != new_sig:
                prev_sigs[tid] = new_sig
                if run_start is None:
                    run_start = row_idx
            elif run_start is not None:
                self.dataChanged.emit(self.index(run_start, 0), self.index(row_idx - 1, 0))
                run_start = None
        if run_start is not None and rows:
            self.dataChanged.emit(self.index(run_start, 0), self.index(len(rows) - 1, 0))

    def rebuild(self, tasks: list[TaskState] | None = None) -> bool:
        """Incrementally sync task rows; returns True only when a full model reset occurred."""
        tasks_map = self._host.sched.tasks
        task_list = list(tasks_map.values()) if tasks is None else tasks
        cur_order_sig = tuple(
            (
                st.id,
                st.status,
                st.login_problem,
                st.order,
                st.ended,
                st.started,
            )
            for st in task_list
        )
        # Ultra-fast O(N) in-place diff when task ordering keys & active filter haven't changed (search empty).
        if (
            self._rows
            and not self._search
            and self._filter == self._last_filter_key
            and self._search == self._last_search_key
            and cur_order_sig == self._last_order_sig
        ):
            self._emit_in_place_updates(tasks_map)
            self._in_place_refresh_count += 1
            return False

        did_reset = super().rebuild()
        self._last_filter_key = self._filter
        self._last_search_key = self._search
        self._last_order_sig = cur_order_sig
        if did_reset:
            self._full_reset_count += 1
        else:
            self._in_place_refresh_count += 1
        return did_reset


class _TransfersStatusBadge(StatusBadge):
    """StatusBadge variant guaranteeing >= 4.5:1 WCAG contrast across all 4 Studio themes."""

    def paintEvent(self, _event) -> None:  # noqa: N802
        fg_map = {"ok": "ok", "warn": "warn", "err": "err", "accent": "accent", "muted": "muted"}
        bg_map = {"ok": "ok_bg", "warn": "warn_bg", "err": "err_bg", "accent": "accent_bg", "muted": "card2"}
        bg = QColor(studio_theme.token(bg_map.get(self._role, "accent_bg")))
        raw_fg = studio_theme.token(fg_map.get(self._role, "accent"))
        fg = QColor(_ensure_wcag_fg(raw_fg, (bg.name(),), 4.5))
        border = QColor(fg.red(), fg.green(), fg.blue(), 54 if studio_theme.is_dark else 42)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QPen(border, 0.9))
        p.setBrush(bg)
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 10.0, 10.0)
        p.setPen(fg)
        p.setFont(self.font())
        p.drawText(self.rect(), Qt.AlignCenter, self.text())
        p.end()


class _ThemedStudioTaskDelegate(StudioTaskDelegate):
    """Theme-reactive StudioTaskDelegate enforcing >= 4.5:1 contrast across obsidian, midnight, alabaster & paper."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._paused_platforms_snap: frozenset[str] = frozenset()
        self._font_cache: dict[tuple, tuple[QFont, QFontMetrics]] = {}

    def set_paused_platforms(self, paused) -> None:
        if isinstance(paused, frozenset):
            self._paused_platforms_snap = paused
        elif isinstance(paused, dict):
            self._paused_platforms_snap = frozenset(paused.keys())
        else:
            self._paused_platforms_snap = frozenset(paused or ())

    def clear_font_cache(self) -> None:
        self._font_cache.clear()

    def _cached_font_metrics(
        self,
        base_font: QFont,
        *,
        pt: float | None = None,
        weight: QFont.Weight | None = None,
        mono: bool = False,
        bold: bool = False,
    ) -> tuple[QFont, QFontMetrics]:
        if mono:
            key = ("mono", pt, bool(bold), studio_theme.scale_pct)
        else:
            w_val = int(weight) if weight is not None else int(base_font.weight())
            key = ("ui", base_font.family(), base_font.pointSizeF(), pt, w_val)
        cached = self._font_cache.get(key)
        if cached is not None:
            return cached
        if len(self._font_cache) >= 64:
            self._font_cache.clear()
        if mono:
            font = mono_font(pt if pt is not None else 8.3, bold=bold)
        else:
            font = QFont(base_font)
            if pt is not None:
                font.setPointSizeF(pt)
            if weight is not None:
                font.setWeight(weight)
        pair = (font, QFontMetrics(font))
        self._font_cache[key] = pair
        return pair

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        st: TaskState | None = index.data(Qt.UserRole)
        if st is None:
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        card = QRectF(option.rect).adjusted(6, 4, -6, -4)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)

        bg_hex = studio_theme.token("sel" if selected else ("hover" if hovered else "card"))
        bg = QColor(bg_hex)
        border = QColor(studio_theme.token("accent" if selected else ("border_strong" if hovered else "border")))
        painter.setBrush(bg)
        painter.setPen(QPen(border, 1.3 if selected else 1.0))
        painter.drawRoundedRect(card, 12.0, 12.0)

        if studio_theme.is_dark:
            hi = QColor(255, 255, 255, 22 if hovered else 13)
            painter.setPen(QPen(hi, 1.0))
            painter.drawLine(QPointF(card.left() + 12.0, card.top() + 0.8), QPointF(card.right() - 12.0, card.top() + 0.8))

        st_role_bar = _STATUS_ROLE_MAP.get(st.status, "muted")
        if st.login_problem in (NEED_LOGIN, NEED_VERIFY):
            st_role_bar = "err" if st.login_problem == NEED_LOGIN else "warn"
        bar_col = QColor(
            studio_theme.token({"ok": "ok", "warn": "warn", "err": "err", "accent": "accent"}.get(st_role_bar, "border_strong"))
        )
        if st_role_bar == "muted":
            bar_col.setAlpha(130)
        painter.setPen(Qt.NoPen)
        painter.setBrush(bar_col)
        painter.drawRoundedRect(QRectF(card.left() + 2.5, card.top() + 13.0, 3.0, max(18.0, card.height() - 26.0)), 1.5, 1.5)

        chk_r = self._check_rect(card)
        paint_checkbox_indicator(painter, chk_r, checked=selected, hovered=hovered)

        plat = st.spec.platform
        p_hex = platform_accent(plat, studio_theme.name)
        av = QRectF(chk_r.right() + 10, card.center().y() - 18, 36, 36)
        av_fill = QColor(p_hex)
        av_fill.setAlpha(34)
        av_edge = QColor(p_hex)
        av_edge.setAlpha(95)
        painter.setBrush(av_fill)
        painter.setPen(QPen(av_edge, 1.0))
        painter.drawRoundedRect(av, 10.0, 10.0)
        av_blended_bg = _alpha_blend_color(p_hex, 34, bg_hex).name()
        av_fg = QColor(_ensure_wcag_fg(p_hex, (av_blended_bg,), 4.5))
        f_av, _ = self._cached_font_metrics(option.font, pt=9.0, weight=QFont.Weight.DemiBold)
        painter.setFont(f_av)
        painter.setPen(av_fg)
        short = PF.short(plat) if PF.is_known(plat) else plat[:2].upper()
        painter.drawText(av, Qt.AlignCenter, short[:2])

        kind_s = str(getattr(st.spec, "kind", "") or "").lower()
        kind_ico_name = (
            "music"
            if "music" in kind_s or "audio" in kind_s
            else (
                "book"
                if "book" in kind_s or "doc" in kind_s
                else ("magnet" if "magnet" in kind_s or plat == "bt" else ("play" if "video" in kind_s else "download"))
            )
        )
        kind_badge = QRectF(av.right() - 12.0, av.bottom() - 12.0, 14.0, 14.0)
        card_base_hex = studio_theme.token("card")
        painter.setBrush(QColor(card_base_hex))
        painter.setPen(QPen(QColor(studio_theme.token("border_strong")), 1.0))
        painter.drawEllipse(kind_badge)
        k_col = _ensure_wcag_fg(
            studio_theme.token("accent" if st.status == RUNNING else "muted"),
            (card_base_hex,),
            4.5,
        )
        k_pix = studio_theme.pixmap(kind_ico_name, color_override=k_col, size=9)
        if not k_pix.isNull():
            painter.drawPixmap(
                int(round(kind_badge.center().x() - 4.5)),
                int(round(kind_badge.center().y() - 4.5)),
                9,
                9,
                k_pix,
            )

        has_folder = self._has_folder_btn(st)
        text_left = av.right() + 12
        text_right = (self._folder_rect(card).left() - 10) if has_folder else (self._cta_rect(card).left() - 12)
        avail_w = max(80.0, text_right - text_left)

        paused_snap = self._paused_platforms_snap
        is_plat_paused = st.status in (QUEUED, PAUSED) and st.spec.platform in paused_snap
        badge_txt = status_label(st)
        if is_plat_paused:
            badge_txt = "平台已暂停"
        elif st.status == RUNNING:
            if getattr(st, "speed", 0) > 0:
                badge_txt = f"↓ {fmt_bytes(st.speed)}/s"
            else:
                msg_now = st.message or ""
                if "转存" in msg_now:
                    badge_txt = "转存与取链"
                elif "清理" in msg_now:
                    badge_txt = "清理临时目录"
                elif "解析" in msg_now or "列表" in msg_now or not getattr(st, "cur_total", 0):
                    badge_txt = "解析分享中"
                else:
                    badge_txt = "准备传输"
        role = _STATUS_ROLE_MAP.get(st.status, "muted")
        if is_plat_paused:
            role = "warn"
        if st.login_problem in (NEED_LOGIN, NEED_VERIFY):
            role = "err" if st.login_problem == NEED_LOGIN else "warn"
        bg_pill_hex = studio_theme.token({"ok": "ok_bg", "warn": "warn_bg", "err": "err_bg", "accent": "accent_bg"}.get(role, "card2"))
        raw_fg_hex = studio_theme.token({"ok": "ok", "warn": "warn", "err": "err", "accent": "accent"}.get(role, "muted"))
        fg = QColor(_ensure_wcag_fg(raw_fg_hex, (bg_pill_hex,), 4.5))
        bg_pill = QColor(bg_pill_hex)
        if st.status == RUNNING and getattr(st, "speed", 0) > 0:
            f_b, fm_b = self._cached_font_metrics(option.font, pt=8.3, mono=True, bold=True)
        else:
            f_b, fm_b = self._cached_font_metrics(option.font, pt=8.5, weight=QFont.Weight.DemiBold)
        badge_w = min(176.0, max(52.0, float(fm_b.horizontalAdvance(badge_txt) + 20)))

        title = _human_task_title(st)
        f_title, fm_title = self._cached_font_metrics(option.font, pt=10.0, weight=QFont.Weight.DemiBold)
        painter.setFont(f_title)
        title_fg = QColor(_ensure_wcag_fg(studio_theme.token("text"), (bg_hex,), 4.5))
        painter.setPen(title_fg)
        title_max_w = max(60.0, avail_w - badge_w - 14.0)
        elided_title = fm_title.elidedText(str(title), Qt.ElideRight, int(title_max_w))
        painter.drawText(QRectF(text_left, card.top() + 10, title_max_w, 20), Qt.AlignVCenter | Qt.AlignLeft, elided_title)

        badge_r = QRectF(text_right - badge_w, card.top() + 10, badge_w, 20)
        painter.setBrush(bg_pill)
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(badge_r, 10.0, 10.0)
        painter.setFont(f_b)
        painter.setPen(fg)
        painter.drawText(badge_r, Qt.AlignCenter, badge_txt)

        cur_done = float(getattr(st, "cur_done", 0) or 0)
        cur_tot = float(getattr(st, "cur_total", 0) or 0)
        tot_ok = float(getattr(st, "ok", 0) or 0)
        tot_n = float(getattr(st, "total", 0) or 0)
        if st.status == DONE:
            raw_pct = 100.0
        elif cur_tot > 0:
            raw_pct = max(0.0, min(100.0, 100.0 * cur_done / cur_tot))
        elif tot_n > 0:
            raw_pct = max(0.0, min(100.0, 100.0 * tot_ok / tot_n))
        else:
            raw_pct = max(0.0, min(100.0, float(getattr(st, "pct", 0.0) or 0.0)))
        pct = self._progress_tracker.value_for(
            str(getattr(st, "id", "") or id(st)),
            raw_pct,
            animate=(st.status == RUNNING and motion_enabled(self.parent() if isinstance(self.parent(), QWidget) else None)),
        )

        meta_x = text_left
        meta_y = card.top() + 34
        ch_tag = _channel_badge_text(st)
        if ch_tag:
            f_ch, fm_ch = self._cached_font_metrics(option.font, pt=7.8, weight=QFont.Weight.DemiBold)
            ch_w = min(132.0, float(fm_ch.horizontalAdvance(ch_tag) + 14))
            ch_r = QRectF(meta_x, meta_y + 1, ch_w, 16.0)
            ch_bg_hex = studio_theme.token("accent_bg")
            ch_fg_hex = _ensure_wcag_fg(studio_theme.token("accent"), (ch_bg_hex,), 4.5)
            painter.setBrush(QColor(ch_bg_hex))
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(ch_r, 6.0, 6.0)
            painter.setFont(f_ch)
            painter.setPen(QColor(ch_fg_hex))
            painter.drawText(ch_r, Qt.AlignCenter, ch_tag)
            meta_x = ch_r.right() + 8.0

        muted_on_bg = QColor(_ensure_wcag_fg(studio_theme.token("muted"), (bg_hex,), 4.5))
        is_error_row = st.status in (FAILED, NEED_LOGIN, NEED_VERIFY) or st.login_problem in (NEED_LOGIN, NEED_VERIFY)
        meta_fg_col = muted_on_bg
        if is_plat_paused:
            base_meta = f"{platform_text(st)} 当前全局暂停 · 点击右侧「恢复平台」开始下载"
        elif is_error_row:
            raw_err_msg = str(getattr(st, "message", "") or "")
            hint_msg = format_human_error_hint(raw_err_msg) if raw_err_msg else ""
            base_meta = hint_msg or raw_err_msg or f"{platform_text(st)} · {status_label(st)}"
            err_tok = "err" if st.status == FAILED else "warn"
            meta_fg_col = QColor(_ensure_wcag_fg(studio_theme.token(err_tok), (bg_hex,), 4.5))
        else:
            base_meta = st.message or f"{platform_text(st)} · 完成 {st.ok} 个文件"
        eta_txt = _format_task_eta(st) if st.status == RUNNING else ""
        if st.status == RUNNING:
            pct_txt = f"{eta_txt} · {int(pct)}%" if eta_txt else f"{int(pct)}%"
        elif pct > 0:
            pct_txt = f"{int(pct)}%"
        else:
            pct_txt = ""
        pct_w = 0.0
        if pct_txt:
            f_pct, fm_pct = self._cached_font_metrics(option.font, pt=8.2, mono=True, bold=True)
            pct_w = float(fm_pct.horizontalAdvance(pct_txt) + 6)
            painter.setFont(f_pct)
            painter.setPen(muted_on_bg)
            painter.drawText(QRectF(text_right - pct_w, meta_y, pct_w, 18), Qt.AlignVCenter | Qt.AlignRight, pct_txt)

        f_meta, fm_meta = self._cached_font_metrics(option.font)
        painter.setFont(f_meta)
        painter.setPen(meta_fg_col)
        meta_r = QRectF(meta_x, meta_y, max(40.0, text_right - meta_x - pct_w - 6.0), 18)
        painter.drawText(
            meta_r,
            Qt.AlignVCenter | Qt.AlignLeft,
            fm_meta.elidedText(str(base_meta), Qt.ElideRight, int(meta_r.width())),
        )

        track = QRectF(card.left() + 14.0, card.bottom() - 8.5, max(60.0, card.width() - 28.0), 3.6)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(studio_theme.token("track")))
        painter.drawRoundedRect(track, 1.8, 1.8)
        if pct > 0:
            fill_w = max(5.0, track.width() * pct / 100.0)
            fill_r = QRectF(track.left(), track.top(), fill_w, track.height())
            base_bar = fg if st.status in (DONE, FAILED, NEED_LOGIN, NEED_VERIFY) else QColor(studio_theme.token("accent"))
            painter.setBrush(base_bar)
            painter.drawRoundedRect(fill_r, 1.8, 1.8)
            if st.status == RUNNING and fill_w > 24.0:
                sx = fill_r.left() + self._shimmer_phase * (fill_w + 48.0) - 24.0
                sh_grad = QLinearGradient(sx - 24.0, 0.0, sx + 24.0, 0.0)
                sh_grad.setColorAt(0.0, QColor(255, 255, 255, 0))
                sh_grad.setColorAt(0.5, QColor(255, 255, 255, 130))
                sh_grad.setColorAt(1.0, QColor(255, 255, 255, 0))
                painter.save()
                clip_p = QPainterPath()
                clip_p.addRoundedRect(fill_r, 1.8, 1.8)
                painter.setClipPath(clip_p)
                painter.setBrush(sh_grad)
                painter.drawRect(fill_r)
                painter.restore()

        zone = self._hover_zone if (hovered and self._hover_row == index.row()) else ""
        show_subtle = hovered or selected
        show_folder_inline = has_folder and (show_subtle or is_error_row)

        if show_folder_inline:
            f_r = self._folder_rect(card)
            painter.save()
            f_hov = zone == "folder"
            if f_hov:
                f_bg = studio_theme.token("hover")
                painter.setBrush(QColor(f_bg))
                painter.setPen(QPen(QColor(studio_theme.token("accent")), 1.0))
                painter.drawRoundedRect(f_r, 8.0, 8.0)
            elif is_error_row:
                f_bg = studio_theme.token("card2")
                painter.setBrush(QColor(f_bg))
                painter.setPen(QPen(QColor(studio_theme.token("border_strong")), 1.0))
                painter.drawRoundedRect(f_r, 8.0, 8.0)
            else:
                f_bg = bg_hex
            f_col = _ensure_wcag_fg(studio_theme.token("accent" if f_hov else ("text" if is_error_row else "muted")), (f_bg,), 4.5)
            f_pix = studio_theme.pixmap("folder", color_override=f_col, size=14)
            if not f_pix.isNull():
                painter.drawPixmap(int(round(f_r.center().x() - 7)), int(round(f_r.center().y() - 7)), 14, 14, f_pix)
            painter.restore()

        act_key, act_lbl = _primary_action_info(st, paused_snap)
        cta = self._cta_rect(card)
        is_primary = act_key in ("login", "verify", "code", "resume_platform", "sniff_takeover", "rebind_url")
        is_framed_recovery = is_primary or act_key == "retry"
        cta_hov = zone == "cta"
        f_btn, _ = self._cached_font_metrics(
            option.font,
            pt=8.9,
            weight=QFont.Weight.DemiBold if is_framed_recovery else QFont.Weight.Medium,
        )
        painter.setFont(f_btn)
        if is_primary:
            cta_bg = studio_theme.token("accent_hover" if cta_hov else "accent")
            cta_fg = _ensure_wcag_fg(studio_theme.token("accent_fg"), (cta_bg,), 4.5)
            painter.setBrush(QColor(cta_bg))
            painter.setPen(QPen(QColor(studio_theme.token("accent")), 1.0))
            painter.drawRoundedRect(cta, 8.0, 8.0)
            painter.setPen(QColor(cta_fg))
            painter.drawText(cta, Qt.AlignCenter, act_lbl)
        elif is_framed_recovery:
            cta_bg = studio_theme.token("hover" if cta_hov else "card2")
            cta_edge = studio_theme.token("accent" if cta_hov else "border_strong")
            cta_fg = _ensure_wcag_fg(studio_theme.token("text"), (cta_bg,), 4.5)
            painter.setBrush(QColor(cta_bg))
            painter.setPen(QPen(QColor(cta_edge), 1.0))
            painter.drawRoundedRect(cta, 8.0, 8.0)
            painter.setPen(QColor(cta_fg))
            painter.drawText(cta, Qt.AlignCenter, act_lbl)
        else:
            if cta_hov:
                sub_bg = studio_theme.token("hover")
                painter.setBrush(QColor(sub_bg))
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(cta, 8.0, 8.0)
            elif show_subtle:
                sub_bg = studio_theme.token("card2")
                painter.setBrush(QColor(sub_bg))
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(cta, 8.0, 8.0)
            else:
                sub_bg = bg_hex
            raw_cta_fg = studio_theme.token("accent" if cta_hov else ("text" if show_subtle else "muted"))
            painter.setPen(QColor(_ensure_wcag_fg(raw_cta_fg, (sub_bg,), 4.5)))
            painter.drawText(cta, Qt.AlignCenter, act_lbl)

        if show_subtle:
            painter.save()
            log_r = self._log_rect(card)
            log_hov = zone == "log"
            log_bg = studio_theme.token("hover") if log_hov else bg_hex
            if log_hov:
                painter.setBrush(QColor(log_bg))
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(log_r, 8.0, 8.0)
            log_fg = _ensure_wcag_fg(studio_theme.token("accent" if log_hov else "muted"), (log_bg,), 4.5)
            painter.setPen(QColor(log_fg))
            painter.drawText(log_r, Qt.AlignCenter, "详情")

            del_r = self._del_rect(card)
            del_hov = zone == "del"
            del_bg = studio_theme.token("err_bg") if del_hov else bg_hex
            if del_hov:
                painter.setBrush(QColor(del_bg))
                painter.setPen(Qt.NoPen)
                painter.drawRoundedRect(del_r, 7.0, 7.0)
            cx, cy = del_r.center().x(), del_r.center().y()
            d = max(3.5, min(del_r.width(), del_r.height()) * 0.19)
            del_fg = _ensure_wcag_fg(studio_theme.token("err" if del_hov else "muted"), (del_bg,), 4.5)
            painter.setPen(QPen(QColor(del_fg), 1.6, Qt.SolidLine, Qt.RoundCap))
            painter.drawLine(int(round(cx - d)), int(round(cy - d)), int(round(cx + d)), int(round(cy + d)))
            painter.drawLine(int(round(cx + d)), int(round(cy - d)), int(round(cx - d)), int(round(cy + d)))
            painter.restore()

        painter.restore()

    def helpEvent(self, event, view, option: QStyleOptionViewItem, index: QModelIndex) -> bool:  # noqa: N802
        if event is not None and index.isValid():
            st: TaskState | None = index.data(Qt.UserRole)
            if st is not None:
                card = QRectF(option.rect).adjusted(6, 4, -6, -4)
                pos = QPointF(event.pos())
                tip = ""
                if self._has_folder_btn(st) and self._folder_rect(card).contains(pos):
                    tip = "打开目录"
                elif self._cta_rect(card).contains(pos):
                    _, act_lbl = _primary_action_info(st, self._paused_platforms_snap)
                    tip = act_lbl
                elif self._log_rect(card).contains(pos):
                    tip = "查看详情"
                elif self._del_rect(card).contains(pos):
                    tip = "移除任务"
                if tip:
                    QToolTip.showText(event.globalPos(), tip, view)
                    return True
                QToolTip.hideText()
        return super().helpEvent(event, view, option, index)


class TransfersPage(QWidget):
    """Unified Queue, Bulk Batches, Archive History, and Right-Drawer Task Inspector."""

    inspect_requested = Signal(str, object)  # title, QWidget
    open_in_sniff_requested = Signal(str)    # url -> open in Sniff Studio for takeover
    search_alt_requested = Signal(str)       # keyword -> search alternative netdisk sources in Discover Hub
    open_capture_requested = Signal()
    open_discover_requested = Signal()
    open_accounts_requested = Signal(str)

    def __init__(self, host_obj, parent: QWidget | None = None):
        super().__init__(parent)
        self._host = host_obj
        self.setObjectName("studioTransfersPage")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self._contrast_pairs: list[tuple[str, str, str]] = []
        self._active_theme_key: str = ""
        self._rebuilding_inspector_theme: bool = False

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 16)
        root.setSpacing(12)

        # Header + Segment + Actions
        head = QHBoxLayout()
        head.setSpacing(12)
        self.title_lbl = QLabel("传输", self)
        self.title_lbl.setProperty("role", "title")
        head.addWidget(self.title_lbl)

        self.sub_seg = PillSegment([("queue", "活跃队列"), ("bulk", "批量批次"), ("archive", "历史归档")], self)
        self.sub_seg.changed.connect(self._on_sub_changed)
        head.addWidget(self.sub_seg)
        head.addStretch(1)

        self.search_box = QLineEdit(self)
        self.search_box.setAccessibleName("搜索任务、平台或状态")
        self.search_box.setClearButtonEnabled(True)
        self.search_box.setFixedWidth(242)
        self._search_action = self.search_box.addAction(
            studio_theme.icon("search", "subtle", 14),
            QLineEdit.LeadingPosition,
        )
        self._search_edit_pending: bool = False
        self._search_debounce_timer = QTimer(self)
        self._search_debounce_timer.setSingleShot(True)
        self._search_debounce_timer.setInterval(75)
        self._search_debounce_timer.timeout.connect(self._flush_search_filter)
        self.search_box.textEdited.connect(self._on_search_text_edited)
        self.search_box.textChanged.connect(self._on_search_text_changed)
        head.addWidget(self.search_box)

        self.retry_all_btn = QPushButton("重试全部异常", self)
        self.retry_all_btn.clicked.connect(self._retry_failed)
        self.clear_done_btn = QPushButton("清理已完成", self)
        self.clear_done_btn.setProperty("tier", "ghost")
        self.clear_done_btn.clicked.connect(self._clear_finished)
        head.addWidget(self.retry_all_btn)
        head.addWidget(self.clear_done_btn)
        root.addLayout(head)

        # Status Filter Tabs (left) separated from telemetry & borderless utility actions (right)
        self.filter_bar = QWidget(self)
        fl = QHBoxLayout(self.filter_bar)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.setSpacing(8)
        self.filter_seg = PillSegment(
            [
                ("all", "全部"),
                ("attention", "需处理"),
                ("running", "下载中"),
                ("queued", "排队"),
                ("done", "已完成"),
            ],
            self.filter_bar,
        )
        self.filter_seg.changed.connect(self.set_filter)
        self._filter_btns: dict[str, QPushButton] = dict(self.filter_seg._buttons)
        fl.addWidget(self.filter_seg)
        fl.addStretch(1)

        self.sparkline = SpeedSparkline(self.filter_bar)
        fl.addWidget(self.sparkline)
        self.speed_lbl = QLabel("空闲", self.filter_bar)
        self.speed_lbl.setFont(mono_font(8.6, bold=True))
        self.speed_lbl.setMinimumWidth(56)
        self.speed_lbl.setProperty("role", "muted")
        fl.addWidget(self.speed_lbl)

        util_div = QFrame(self.filter_bar)
        util_div.setObjectName("studioDialogDivider")
        util_div.setFixedSize(1, 16)
        fl.addWidget(util_div)

        self.multi_select_btn = QPushButton("多选", self.filter_bar)
        self.multi_select_btn.setProperty("tier", "ghost")
        self.multi_select_btn.setCheckable(True)
        self.multi_select_btn.setCursor(Qt.PointingHandCursor)
        self.multi_select_btn.setToolTip("点击卡片或复选框切换选择")
        self.multi_select_btn.toggled.connect(self._toggle_multi_select)
        fl.addWidget(self.multi_select_btn)

        self.select_all_btn = QPushButton("全选", self.filter_bar)
        self.select_all_btn.setProperty("tier", "ghost")
        self.select_all_btn.setCursor(Qt.PointingHandCursor)
        self.select_all_btn.clicked.connect(self._toggle_select_all_tasks)
        fl.addWidget(self.select_all_btn)

        # Hidden compatible controls tucked into the unified "策略" menu
        self.watch_limit_btn = QPushButton("限速 2M", self.filter_bar)
        self.watch_limit_btn.setProperty("pill", True)
        self.watch_limit_btn.setCheckable(True)
        self.watch_limit_btn.setToolTip("开启限速 2 MB/s，关闭恢复全速")
        self.watch_limit_btn.toggled.connect(self._toggle_watch_speed_limit)
        self.watch_limit_btn.hide()

        self.post_action_combo = QComboBox(self.filter_bar)
        self.post_action_combo.setMaximumWidth(142)
        self.post_action_combo.setToolTip("全部下载完成后执行")
        for key, label in (
            ("none", "完成后：无动作"),
            ("notify", "完成后：声音/通知提醒"),
            ("extract_zip", "完成后：自动安全解压 .zip"),
            ("sleep", "完成后：60秒倒计时休眠"),
        ):
            self.post_action_combo.addItem(label, key)
        self.post_action_combo.hide()

        self.trash_after_unpack_cb = QCheckBox("解压成功后将原压缩包移入回收站", self.filter_bar)
        self.trash_after_unpack_cb.setChecked(False)
        self.trash_after_unpack_cb.setToolTip("解压后将原压缩包移入回收站")
        self.trash_after_unpack_cb.hide()

        self.policy_btn = QPushButton("策略", self.filter_bar)
        self.policy_btn.setProperty("tier", "ghost")
        self.policy_btn.setIcon(studio_theme.icon("sliders", "muted", 13))
        self.policy_btn.setCursor(Qt.PointingHandCursor)
        self.policy_btn.setToolTip("设置下载限速和完成后的操作")
        policy_menu = QMenu(self.policy_btn)
        self._policy_menu = policy_menu
        self._act_watch_limit = policy_menu.addAction("开启看剧限速（2 MB/s）")
        self._act_watch_limit.setCheckable(True)
        self._act_watch_limit.toggled.connect(self.watch_limit_btn.setChecked)
        self.watch_limit_btn.toggled.connect(self._act_watch_limit.setChecked)
        self._act_trash_after_unpack = policy_menu.addAction("解压成功后将原压缩包移入回收站")
        self._act_trash_after_unpack.setCheckable(True)
        self._act_trash_after_unpack.setChecked(False)
        self._act_trash_after_unpack.toggled.connect(self.trash_after_unpack_cb.setChecked)
        self.trash_after_unpack_cb.toggled.connect(self._act_trash_after_unpack.setChecked)
        policy_menu.addSeparator()
        post_sub = policy_menu.addMenu("队列全部完成后")
        self._post_action_acts: list = []
        for idx in range(self.post_action_combo.count()):
            lbl = self.post_action_combo.itemText(idx)
            act = post_sub.addAction(lbl)
            act.setCheckable(True)
            act.setChecked(idx == 0)
            act.triggered.connect(lambda _c=False, i=idx: self.post_action_combo.setCurrentIndex(i))
            self._post_action_acts.append(act)

        def _sync_policy_ui(_idx: int = 0) -> None:
            cur = self.post_action_combo.currentIndex()
            for i, a in enumerate(self._post_action_acts):
                a.setChecked(i == cur)
            tags: list[str] = []
            if self.watch_limit_btn.isChecked():
                tags.append("2M")
            if cur > 0:
                tags.append("完成后")
            self.policy_btn.setText(f"策略 · {'/'.join(tags)}" if tags else "策略")
            self.policy_btn.setProperty("bridge", "active" if tags else "")
            self.policy_btn.style().unpolish(self.policy_btn)
            self.policy_btn.style().polish(self.policy_btn)
            self._sync_header_icons()

        self.post_action_combo.currentIndexChanged.connect(_sync_policy_ui)
        self.watch_limit_btn.toggled.connect(lambda _b: _sync_policy_ui())
        self.policy_btn.setMenu(policy_menu)

        self.pause_menu_btn = QPushButton("暂停控制", self.filter_bar)
        self.pause_menu_btn.setProperty("tier", "ghost")
        self.pause_menu_btn.setIcon(studio_theme.icon("pause", "muted", 13))
        self.pause_menu_btn.setCursor(Qt.PointingHandCursor)
        self.pause_menu_btn.setToolTip("暂停排队调度或全部暂停（含运行中）")
        pause_ctrl_menu = QMenu(self.pause_menu_btn)
        self._pause_ctrl_menu = pause_ctrl_menu
        pause_ctrl_menu.addAction("暂停排队（不打断运行中）", self._pause_queue_only)
        pause_ctrl_menu.addAction("继续排队调度", self._resume_queue_only)
        pause_ctrl_menu.addSeparator()
        pause_ctrl_menu.addAction("全部暂停（含运行中）", self._pause_all_transfers)
        pause_ctrl_menu.addAction("全部继续", self._resume_all_transfers)
        self.pause_menu_btn.setMenu(pause_ctrl_menu)
        fl.addWidget(self.pause_menu_btn)
        fl.addWidget(self.policy_btn)
        root.addWidget(self.filter_bar)

        self._shut = False
        self._prev_active_count = 0
        self._post_action_fired = False
        self._batch_active_refs: dict[str, tuple[ResultOwnerRef, tuple]] = {}
        self._historical_owned_paths: dict[object, tuple[str, str, str]] = {}
        self._processed_post_keys: set[tuple] = set()
        self._refresh_dirty = False
        self._paused_dirty = False
        self._bulk_dirty = False
        self._paused_banner_sig: tuple | None = None
        self._diag_banner_sig: tuple | None = None
        self._diag_input_sig: tuple | None = None
        self._last_task_struct_sig: tuple | None = None
        self._last_counts_sig: tuple | None = None
        self._last_filter_labels: dict[str, str] = {}
        self._last_empty_sig: tuple | None = None
        self._last_bulk_bar_sig: tuple | None = None
        self._recorded_historical_done: set[tuple] = set()
        self._bulk_row_order: list[str] = []
        self._bulk_row_widgets: dict[str, dict] = {}
        self._bulk_in_place_updates: int = 0
        self._bulk_full_rebuilds: int = 0
        self._arch_row_order: list[str] = []
        self._arch_row_widgets: dict[str, dict] = {}
        self._arch_kpi_cards: tuple[KpiMetricCard, KpiMetricCard, KpiMetricCard] | None = None
        self._arch_in_place_updates: int = 0
        self._arch_full_rebuilds: int = 0
        self._progress_refresh_timer = QTimer(self, singleShot=True, interval=100, timeout=self.refresh)
        self._arch_load_gen: int = 0
        self._arch_worker = None
        self._unpack_workers: set = set()
        self._inspector_workers: set = set()
        self._rename_plan_gen: int = 0
        self._rename_plan_worker = None
        self._paused_platforms_snap: frozenset[str] = frozenset()
        self._saved_speed_limit_kb = int(getattr(self._host.s, "global_download_kb", 0) or 0)
        self._saved_speed_limits: tuple[int, int] | None = None
        self._spark_timer = QTimer(self)
        self._spark_timer.setInterval(1200)
        self._spark_timer.timeout.connect(self._sample_speed)
        self._observe_batch_state(list(self._host.sched.tasks.values()))
        self._shimmer_timer = QTimer(self)
        self._shimmer_timer.setInterval(50)
        self._shimmer_timer.timeout.connect(self._tick_shimmer)
        self._shimmer_clock = bind_frame_clock(self, self._on_shimmer_frame)
        self._shimmer_last_ts: float | None = None

        # Pause Recovery Banner (global queue pause or per-platform pause)
        self.pause_banner = StudioCard(self, padding=(14, 10, 14, 10), spacing=6)
        self.pause_banner.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.pause_banner.setMinimumHeight(52)
        pb_lay = self.pause_banner.body_layout()
        self._pause_row = QHBoxLayout()
        self._pause_row.setContentsMargins(0, 0, 0, 0)
        self._pause_row.setSpacing(10)
        self._pause_lbl = QLabel("", self.pause_banner)
        self._pause_row.addWidget(self._pause_lbl, 1)
        self._resume_q_btn = QPushButton("立即继续全部队列", self.pause_banner)
        self._resume_q_btn.setProperty("tier", "primary")
        self._resume_q_btn.clicked.connect(self._on_banner_global_resume_clicked)
        self._pause_row.addWidget(self._resume_q_btn)
        self._resume_plat_row = QHBoxLayout()
        self._resume_plat_row.setContentsMargins(0, 0, 0, 0)
        self._resume_plat_row.setSpacing(6)
        self._pause_row.addLayout(self._resume_plat_row)
        pb_lay.addLayout(self._pause_row)
        self.pause_banner.hide()
        root.addWidget(self.pause_banner)

        # Smart Diagnostic & Recovery Summary Banner (P5)
        self.diag_banner = StudioCard(self, padding=(14, 9, 14, 9), spacing=4)
        self.diag_banner.setObjectName("studioSurfaceCard")
        self.diag_banner.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        db_lay = self.diag_banner.body_layout()
        diag_row = QHBoxLayout()
        diag_row.setContentsMargins(0, 0, 0, 0)
        diag_row.setSpacing(10)
        self._diag_badge = _TransfersStatusBadge("诊断建议", "warn", self.diag_banner)
        diag_words = QVBoxLayout()
        diag_words.setContentsMargins(0, 0, 0, 0)
        diag_words.setSpacing(1)
        self._diag_lbl = QLabel("", self.diag_banner)
        self._diag_lbl.setTextFormat(Qt.PlainText)
        df = QFont(self._diag_lbl.font())
        df.setWeight(QFont.Weight.DemiBold)
        self._diag_lbl.setFont(df)
        diag_words.addWidget(self._diag_lbl)
        diag_row.addWidget(self._diag_badge, 0, Qt.AlignVCenter)
        diag_row.addLayout(diag_words, 1)
        self._diag_actions_row = QHBoxLayout()
        self._diag_actions_row.setContentsMargins(0, 0, 0, 0)
        self._diag_actions_row.setSpacing(6)
        diag_row.addLayout(self._diag_actions_row)
        db_lay.addLayout(diag_row)
        self.diag_banner.hide()
        root.addWidget(self.diag_banner)

        # Non-modal inline extraction-code recovery bubble (P6)
        self._inline_code_task_id: str = ""
        self.inline_code_bar = QFrame(self)
        self.inline_code_bar.setObjectName("studioInlineCodeBar")
        ic_lay = QHBoxLayout(self.inline_code_bar)
        ic_lay.setContentsMargins(14, 8, 14, 8)
        ic_lay.setSpacing(8)
        self._inline_code_badge = _TransfersStatusBadge("补填提取码", "accent", self.inline_code_bar)
        self._inline_code_lbl = QLabel("", self.inline_code_bar)
        self._inline_code_lbl.setTextFormat(Qt.PlainText)
        self.inline_code_edit = QLineEdit(self.inline_code_bar)
        self.inline_code_edit.setAccessibleName("补填提取码")
        self.inline_code_edit.setFixedWidth(210)
        self.inline_code_edit.returnPressed.connect(self._submit_inline_code)
        ic_apply = QPushButton("应用并重试", self.inline_code_bar)
        ic_apply.setProperty("tier", "primary")
        ic_apply.clicked.connect(self._submit_inline_code)
        ic_close = QPushButton("关闭", self.inline_code_bar)
        ic_close.setProperty("tier", "ghost")
        ic_close.clicked.connect(self.inline_code_bar.hide)
        ic_lay.addWidget(self._inline_code_badge)
        ic_lay.addWidget(self._inline_code_lbl, 1)
        ic_lay.addWidget(self.inline_code_edit)
        ic_lay.addWidget(ic_apply)
        ic_lay.addWidget(ic_close)
        self.inline_code_bar.hide()
        root.addWidget(self.inline_code_bar)

        # Stacked Subviews + Wide-screen Collapsible Right Split Inspector (>=1240px)
        self._body_split = QHBoxLayout()
        self._body_split.setContentsMargins(0, 0, 0, 0)
        self._body_split.setSpacing(12)
        self.stack = FadeSlideStack(self)
        self._body_split.addWidget(self.stack, 1)

        self.split_inspector = QFrame(self)
        self.split_inspector.setObjectName("studioSplitInspector")
        self.split_inspector.setFixedWidth(360)
        si_lay = QVBoxLayout(self.split_inspector)
        si_lay.setContentsMargins(14, 12, 14, 12)
        si_lay.setSpacing(8)
        si_head = QHBoxLayout()
        self._split_title = QLabel("任务详情", self.split_inspector)
        self._split_title.setProperty("role", "section")
        si_close = QPushButton("收起", self.split_inspector)
        si_close.setProperty("tier", "ghost")
        si_close.setCursor(Qt.PointingHandCursor)
        si_close.clicked.connect(self.hide_split_inspector)
        si_head.addWidget(self._split_title, 1)
        si_head.addWidget(si_close)
        si_lay.addLayout(si_head)
        self._split_scroll = QScrollArea(self.split_inspector)
        self._split_scroll.setWidgetResizable(True)
        self._split_scroll.setFrameShape(QFrame.NoFrame)
        si_lay.addWidget(self._split_scroll, 1)
        self.split_inspector.hide()
        self._inspected_task_id: str = ""
        self._body_split.addWidget(self.split_inspector)
        root.addLayout(self._body_split, 1)

        # 0: Queue ListView + Calm EmptyState stack
        self.queue_stack = QStackedWidget(self.stack)
        self.model = _IncrementalStudioTransferModel(self._host, self)
        self.list_view = QListView(self.queue_stack)
        self.list_view.setModel(self.model)
        self.list_view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list_view.setMouseTracking(True)
        self.list_view.setResizeMode(QListView.Adjust)
        self.list_view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list_view.setFrameShape(QFrame.NoFrame)
        self.list_view.setStyleSheet("QListView { background: transparent; border: none; }")
        self.delegate = _ThemedStudioTaskDelegate(self.list_view)
        self.delegate.action_triggered.connect(self._on_row_action)
        self.delegate.folder_triggered.connect(self._open_task_folder)
        self.delegate.inspect_triggered.connect(self.open_inspector)
        self.delegate.remove_triggered.connect(self._remove_one_task)
        self.delegate.toggle_select_triggered.connect(self._toggle_index_selection)
        self.list_view.setItemDelegate(self.delegate)
        self.list_view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list_view.customContextMenuRequested.connect(self._on_queue_context_menu)
        self.list_view.doubleClicked.connect(lambda idx: self.open_inspector(idx.data(Qt.UserRole)))
        QShortcut(QKeySequence(Qt.Key_Delete), self.list_view, self._remove_selected, context=Qt.WidgetShortcut)
        QShortcut(QKeySequence.SelectAll, self.list_view, self._select_all_tasks, context=Qt.WidgetShortcut)
        QShortcut(QKeySequence(Qt.Key_Space), self.list_view, self._toggle_selected_pause, context=Qt.WidgetShortcut)
        QShortcut(QKeySequence(Qt.Key_Return), self.list_view, self._inspect_current_row, context=Qt.WidgetShortcut)
        self.queue_stack.addWidget(self.list_view)

        self.queue_empty_state = EmptyState(
            "暂无下载任务",
            "可粘贴链接开始下载。",
            icon_name="download",
            action_text="前往采集",
            on_action=self.open_capture_requested.emit,
            secondary_text="搜索网盘",
            on_secondary=self.open_discover_requested.emit,
            parent=self.queue_stack,
        )
        self.queue_stack.addWidget(self.queue_empty_state)
        self.stack.addWidget(self.queue_stack)

        # 1: Bulk Batches (top batch bar + scrollable container)
        self._bulk_selected_ids: set[str] = set()
        self._bulk_checks: dict[str, QCheckBox] = {}
        bulk_page = QWidget(self.stack)
        bulk_page_lay = QVBoxLayout(bulk_page)
        bulk_page_lay.setContentsMargins(0, 0, 0, 0)
        bulk_page_lay.setSpacing(8)
        self._bulk_top_bar = QFrame(bulk_page)
        self._bulk_top_bar.setObjectName("studioSurfaceCard")
        btl = QHBoxLayout(self._bulk_top_bar)
        btl.setContentsMargins(12, 8, 12, 8)
        btl.setSpacing(8)
        self.bulk_sel_all_cb = QCheckBox("全选批次", self._bulk_top_bar)
        self.bulk_sel_all_cb.clicked.connect(self._toggle_select_all_bulk)
        btl.addWidget(self.bulk_sel_all_cb)
        self.bulk_sel_lbl = QLabel("已选 0 个批次", self._bulk_top_bar)
        self.bulk_sel_lbl.setProperty("role", "muted")
        btl.addWidget(self.bulk_sel_lbl)
        btl.addStretch(1)
        b_cancel = QPushButton("取消所选", self._bulk_top_bar)
        b_cancel.clicked.connect(self._cancel_selected_bulk)
        b_del = QPushButton("删除所选", self._bulk_top_bar)
        b_del.setProperty("tier", "danger")
        b_del.clicked.connect(self._delete_selected_bulk)
        b_clean = QPushButton("清理已结束批次", self._bulk_top_bar)
        b_clean.setProperty("tier", "ghost")
        b_clean.clicked.connect(self._clear_finished_bulk)
        for btn in (b_cancel, b_del, b_clean):
            btl.addWidget(btn)
        self._bulk_top_bar.hide()
        bulk_page_lay.addWidget(self._bulk_top_bar)

        bulk_scroll = QScrollArea(bulk_page)
        bulk_scroll.setWidgetResizable(True)
        bulk_scroll.setFrameShape(QFrame.NoFrame)
        self.bulk_host = QWidget(bulk_scroll)
        self.bulk_lay = QVBoxLayout(self.bulk_host)
        self.bulk_lay.setContentsMargins(0, 4, 8, 8)
        self.bulk_lay.setSpacing(10)
        bulk_scroll.setWidget(self.bulk_host)
        bulk_page_lay.addWidget(bulk_scroll, 1)
        self.stack.addWidget(bulk_page)

        # 2: Archive History (top multi-select/delete bar + scrollable container)
        self._arch_selected_keys: set[str] = set()
        self._arch_checks: dict[str, QCheckBox] = {}
        arch_page = QWidget(self.stack)
        arch_page_lay = QVBoxLayout(arch_page)
        arch_page_lay.setContentsMargins(0, 0, 0, 0)
        arch_page_lay.setSpacing(8)
        self._arch_top_bar = QFrame(arch_page)
        self._arch_top_bar.setObjectName("studioSurfaceCard")
        atl = QHBoxLayout(self._arch_top_bar)
        atl.setContentsMargins(12, 8, 12, 8)
        atl.setSpacing(8)
        self.arch_sel_all_cb = QCheckBox("全选归档", self._arch_top_bar)
        self.arch_sel_all_cb.clicked.connect(self._toggle_select_all_archive)
        atl.addWidget(self.arch_sel_all_cb)
        self.arch_sel_lbl = QLabel("已选 0 条", self._arch_top_bar)
        self.arch_sel_lbl.setProperty("role", "muted")
        atl.addWidget(self.arch_sel_lbl)
        atl.addStretch(1)
        a_open = QPushButton("打开归档目录", self._arch_top_bar)
        a_open.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(archive_file().parent))))
        a_del = QPushButton("删除所选", self._arch_top_bar)
        a_del.setProperty("tier", "danger")
        a_del.clicked.connect(self._delete_selected_archive)
        a_clr = QPushButton("清空全部归档", self._arch_top_bar)
        a_clr.setProperty("tier", "ghost")
        a_clr.clicked.connect(self._clear_all_archive)
        for btn in (a_open, a_del, a_clr):
            atl.addWidget(btn)
        self._arch_top_bar.hide()
        arch_page_lay.addWidget(self._arch_top_bar)

        arch_scroll = QScrollArea(arch_page)
        arch_scroll.setWidgetResizable(True)
        arch_scroll.setFrameShape(QFrame.NoFrame)
        self.arch_host = QWidget(arch_scroll)
        self.arch_lay = QVBoxLayout(self.arch_host)
        self.arch_lay.setContentsMargins(0, 4, 8, 8)
        self.arch_lay.setSpacing(8)
        arch_scroll.setWidget(self.arch_host)
        arch_page_lay.addWidget(arch_scroll, 1)
        self.stack.addWidget(arch_page)

        # Multi-select batch bar
        self.bulk_bar = QFrame(self)
        self.bulk_bar.setObjectName("studioBulkBar")
        bbl = QHBoxLayout(self.bulk_bar)
        bbl.setContentsMargins(14, 8, 14, 8)
        bbl.setSpacing(8)
        self.sel_count_lbl = QLabel("", self.bulk_bar)
        bbl.addWidget(self.sel_count_lbl)
        bbl.addStretch(1)
        for lbl, fn, tier in (
            ("全选", self._select_all_tasks, "ghost"),
            ("取消选择", self._clear_selection, "ghost"),
            ("暂停所选", self._pause_selected, ""),
            ("继续所选", self._resume_selected, ""),
            ("置顶优先", self._prioritize_selected_front, ""),
            ("移至队尾", self._prioritize_selected_back, ""),
            ("重试所选", self._retry_selected, ""),
            ("删除所选", self._remove_selected, "danger"),
        ):
            btn = QPushButton(lbl, self.bulk_bar)
            if tier:
                btn.setProperty("tier", tier)
            btn.clicked.connect(fn)
            bbl.addWidget(btn)
        self.bulk_bar.hide()
        root.addWidget(self.bulk_bar)

        self.list_view.selectionModel().selectionChanged.connect(self._update_bulk_bar)
        self._host.tasks_updated.connect(self._on_tasks_updated)
        self._host.status_changed.connect(self._on_status_changed)
        self._host.bulk_changed.connect(self._on_bulk_changed)
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self.refresh()

    def theme_contrast_pairs(self) -> list[tuple[str, str, str]]:
        """Return (surface_role, fg_hex, bg_hex) pairs active on TransfersPage, all >= 4.5:1."""
        return list(self._contrast_pairs)

    def _sync_header_icons(self) -> None:
        if not _is_qt_valid(self):
            return
        bg_hex = studio_theme.token("bg")
        surface_hex = studio_theme.token("surface")
        card_hex = studio_theme.token("card")
        card2_hex = studio_theme.token("card2")
        input_hex = studio_theme.token("input")
        hover_hex = studio_theme.token("hover")
        search_fg = _ensure_wcag_fg(studio_theme.token("subtle"), (input_hex,), 4.5)
        ghost_fg = _ensure_wcag_fg(studio_theme.token("muted"), (bg_hex, surface_hex, card_hex, card2_hex, hover_hex), 4.5)
        active_btn_fg = _ensure_wcag_fg(studio_theme.token("text"), (card2_hex, hover_hex), 4.5)
        if getattr(self, "_search_action", None) is not None:
            self._search_action.setIcon(studio_theme.icon("search", color_override=search_fg, size=14))
        if hasattr(self, "policy_btn"):
            pol_active = self.policy_btn.property("bridge") == "active"
            self.policy_btn.setIcon(
                studio_theme.icon("sliders", color_override=active_btn_fg if pol_active else ghost_fg, size=13)
            )
        if hasattr(self, "pause_menu_btn"):
            self.pause_menu_btn.setIcon(studio_theme.icon("pause", color_override=ghost_fg, size=13))
        if hasattr(self, "queue_empty_state") and _is_qt_valid(self.queue_empty_state):
            empty_ico_fg = _ensure_wcag_fg(studio_theme.token("muted"), (bg_hex, surface_hex, card_hex), 4.5)
            self.queue_empty_state.icon_badge.setPixmap(
                studio_theme.pixmap(self.queue_empty_state._icon_name, color_override=empty_ico_fg, size=24)
            )

    def _restyle_kpi_cards(self) -> None:
        import weakref

        if not hasattr(self, "arch_host") or not _is_qt_valid(self.arch_host):
            return
        surface_hex = studio_theme.token("surface")
        card_hex = studio_theme.token("card")
        for kpi in self.arch_host.findChildren(KpiMetricCard):
            if not getattr(kpi, "_s04_wrapped_restyle", False):
                kpi._s04_wrapped_restyle = True
                orig_restyle = kpi._restyle
                card_ref = weakref.ref(kpi)

                def _safe_kpi_restyle(*args, _orig=orig_restyle, _ref=card_ref):
                    _orig(*args)
                    card_obj = _ref()
                    if not _is_qt_valid(card_obj):
                        return
                    s_hex = studio_theme.token("surface")
                    c_hex = studio_theme.token("card")
                    r_key = getattr(card_obj, "_role", "text")
                    r_tok = r_key if r_key in ("ok", "warn", "err", "accent") else "text"
                    sc = _ensure_wcag_fg(studio_theme.token(r_tok), (s_hex, c_hex), 4.5)
                    p = card_obj.value_lbl.palette()
                    p.setColor(QPalette.WindowText, QColor(sc))
                    card_obj.value_lbl.setPalette(p)
                    card_obj.value_lbl.setForegroundRole(QPalette.WindowText)
                    card_obj.value_lbl.setStyleSheet(f"color: {sc}; background: transparent;")

                kpi._restyle = _safe_kpi_restyle
            role = getattr(kpi, "_role", "text")
            raw_tok = role if role in ("ok", "warn", "err", "accent") else "text"
            safe_col = _ensure_wcag_fg(studio_theme.token(raw_tok), (surface_hex, card_hex), 4.5)
            pal = kpi.value_lbl.palette()
            pal.setColor(QPalette.WindowText, QColor(safe_col))
            kpi.value_lbl.setPalette(pal)
            kpi.value_lbl.setForegroundRole(QPalette.WindowText)
            kpi.value_lbl.setStyleSheet(f"color: {safe_col}; background: transparent;")
            kpi.update()

    def apply_theme(self, *_args) -> None:
        """Idempotently reskin TransfersPage across obsidian, midnight, alabaster & paper (all >= 4.5:1)."""
        if getattr(self, "_shut", False) or not _is_qt_valid(self):
            return
        bg_hex = studio_theme.token("bg")
        surface_hex = studio_theme.token("surface")
        card_hex = studio_theme.token("card")
        card2_hex = studio_theme.token("card2")
        input_hex = studio_theme.token("input")
        hover_hex = studio_theme.token("hover")
        pressed_hex = studio_theme.token("pressed")
        sel_hex = studio_theme.token("sel")
        divider_hex = studio_theme.token("divider")
        border_hex = studio_theme.token("qss_border")
        border_strong_hex = studio_theme.token("qss_border_strong")
        border_solid_hex = studio_theme.token("border_strong")
        accent_hex = studio_theme.token("accent")
        accent_bg_hex = studio_theme.token("accent_bg")
        ok_bg_hex = studio_theme.token("ok_bg")
        warn_bg_hex = studio_theme.token("warn_bg")
        err_bg_hex = studio_theme.token("err_bg")

        is_dark = studio_theme.is_dark
        pri_bg = studio_theme.token("accent")
        pri_hover = studio_theme.token("accent_hover")
        pri_pressed = studio_theme.token("accent_pressed")
        pri_fg = _ensure_wcag_fg(studio_theme.token("accent_fg"), (pri_bg, pri_hover, pri_pressed), 4.5)

        all_surfaces = (bg_hex, surface_hex, card_hex, card2_hex, input_hex, hover_hex, sel_hex)
        text_fg = _ensure_wcag_fg(studio_theme.token("text"), all_surfaces, 4.5)
        muted_fg = _ensure_wcag_fg(studio_theme.token("muted"), all_surfaces, 4.5)
        subtle_fg = _ensure_wcag_fg(studio_theme.token("subtle"), (bg_hex, surface_hex, card_hex, card2_hex, input_hex), 4.5)
        disabled_fg = studio_theme.token("disabled")

        seg_pill_bg = card2_hex if is_dark else card_hex
        seg_idle_fg = _ensure_wcag_fg(studio_theme.token("muted"), (input_hex, hover_hex), 4.5)
        seg_active_fg = _ensure_wcag_fg(studio_theme.token("text"), (seg_pill_bg, input_hex), 4.5)

        btn_fg = _ensure_wcag_fg(studio_theme.token("text"), (card2_hex, hover_hex, pressed_hex), 4.5)
        ghost_fg = _ensure_wcag_fg(studio_theme.token("muted"), (bg_hex, surface_hex, card_hex, card2_hex, hover_hex), 4.5)
        pill_idle_fg = _ensure_wcag_fg(studio_theme.token("muted"), (bg_hex, surface_hex, card_hex, card2_hex), 4.5)

        ok_on_surface = _ensure_wcag_fg(studio_theme.token("ok"), (surface_hex, card_hex), 4.5)
        ok_on_badge = _ensure_wcag_fg(studio_theme.token("ok"), (ok_bg_hex,), 4.5)
        warn_on_surface = _ensure_wcag_fg(studio_theme.token("warn"), (surface_hex, card_hex), 4.5)
        warn_on_badge = _ensure_wcag_fg(studio_theme.token("warn"), (warn_bg_hex,), 4.5)
        err_on_surface = _ensure_wcag_fg(studio_theme.token("err"), (surface_hex, card_hex), 4.5)
        err_on_badge = _ensure_wcag_fg(studio_theme.token("err"), (err_bg_hex,), 4.5)
        accent_on_surface = _ensure_wcag_fg(accent_hex, (surface_hex, card_hex), 4.5)
        accent_on_badge = _ensure_wcag_fg(accent_hex, (accent_bg_hex,), 4.5)
        accent_fg_on_accent = _ensure_wcag_fg(studio_theme.token("accent_fg"), (accent_hex,), 4.5)
        search_icon_fg = _ensure_wcag_fg(studio_theme.token("subtle"), (input_hex,), 4.5)

        self._contrast_pairs = [
            ("page_title_on_bg", text_fg, bg_hex),
            ("muted_telemetry_on_bg", muted_fg, bg_hex),
            ("sub_segment_idle_on_input", seg_idle_fg, input_hex),
            ("sub_segment_active_on_pill", seg_active_fg, seg_pill_bg),
            ("filter_capsule_idle_on_input", seg_idle_fg, input_hex),
            ("filter_capsule_active_on_pill", seg_active_fg, seg_pill_bg),
            ("search_text_on_input", text_fg, input_hex),
            ("search_icon_on_input", search_icon_fg, input_hex),
            ("task_card_title_on_card", text_fg, card_hex),
            ("task_card_title_on_sel", text_fg, sel_hex),
            ("task_card_meta_on_card", muted_fg, card_hex),
            ("task_error_hint_on_card", err_on_surface, card_hex),
            ("task_badge_ok", ok_on_badge, ok_bg_hex),
            ("task_badge_warn", warn_on_badge, warn_bg_hex),
            ("task_badge_err", err_on_badge, err_bg_hex),
            ("task_badge_accent", accent_on_badge, accent_bg_hex),
            ("task_cta_primary_on_accent", accent_fg_on_accent, accent_hex),
            ("pause_banner_text_on_card", text_fg, card_hex),
            ("diag_banner_text_on_surface", text_fg, surface_hex),
            ("diag_banner_badge_warn", warn_on_badge, warn_bg_hex),
            ("diag_banner_badge_err", err_on_badge, err_bg_hex),
            ("inline_code_bar_text_on_card2", text_fg, card2_hex),
            ("bulk_selection_bar_text_on_card2", text_fg, card2_hex),
            ("bulk_batch_card_text_on_card", text_fg, card_hex),
            ("bulk_batch_meta_on_card", muted_fg, card_hex),
            ("archive_kpi_text_on_surface", text_fg, surface_hex),
            ("archive_kpi_ok_on_surface", ok_on_surface, surface_hex),
            ("archive_kpi_accent_on_surface", accent_on_surface, surface_hex),
            ("archive_row_text_on_card", text_fg, card_hex),
            ("inspector_text_on_surface", text_fg, surface_hex),
            ("inspector_error_hint_on_surface", err_on_surface, surface_hex),
            ("inspector_unpack_primary_btn", pri_fg, pri_bg),
            ("inspector_unpack_checkbox_on_surface", text_fg, surface_hex),
            ("inspector_log_text_on_input", text_fg, input_hex),
            ("button_std_on_card2", btn_fg, card2_hex),
            ("button_ghost_on_surface", ghost_fg, surface_hex),
            ("button_danger_on_err_bg", err_on_badge, err_bg_hex),
        ]

        card_r = int(studio_theme.metric("card_r"))
        btn_py = int(studio_theme.metric("btn_py"))
        btn_px = int(studio_theme.metric("btn_px"))
        pill_py = int(studio_theme.metric("pill_py"))
        pill_px = int(studio_theme.metric("pill_px"))

        qss = f"""
        QWidget#studioTransfersPage {{
            background: {bg_hex};
            color: {text_fg};
        }}
        QWidget#studioTransfersPage QLabel {{
            background: transparent;
            color: {text_fg};
        }}
        QWidget#studioTransfersPage QLabel[role="title"],
        QWidget#studioTransfersPage QLabel[role="section"],
        QWidget#studioTransfersPage QLabel[role="strong"] {{
            color: {text_fg};
        }}
        QWidget#studioTransfersPage QLabel[role="muted"] {{
            color: {muted_fg};
        }}
        QWidget#studioTransfersPage QLabel[role="subtle"] {{
            color: {subtle_fg};
        }}
        QWidget#studioTransfersPage QLabel[role="ok"] {{
            color: {ok_on_surface};
        }}
        QWidget#studioTransfersPage QLabel[role="warn"] {{
            color: {warn_on_surface};
        }}
        QWidget#studioTransfersPage QLabel[role="err"],
        QWidget#studioTransfersPage QLabel[role="danger"] {{
            color: {err_on_surface};
        }}
        QWidget#studioTransfersPage QFrame#studioSegmentBox {{
            background: {input_hex};
            border: 1px solid {border_hex};
            border-radius: 8px;
        }}
        QWidget#studioTransfersPage QFrame#studioSegmentBox QPushButton {{
            background: transparent;
            color: {seg_idle_fg};
            border: none;
            border-radius: 6px;
            padding: 5px 12px;
            font-weight: 500;
        }}
        QWidget#studioTransfersPage QFrame#studioSegmentBox QPushButton:hover {{
            color: {text_fg};
        }}
        QWidget#studioTransfersPage QFrame#studioSegmentBox QPushButton:checked {{
            background: transparent;
            color: {seg_active_fg};
            font-weight: 600;
        }}
        QWidget#studioTransfersPage QFrame#studioCard,
        QWidget#studioTransfersPage QFrame[card="true"] {{
            background: {card_hex};
            border: 1px solid {border_hex};
            border-radius: {card_r}px;
        }}
        QWidget#studioTransfersPage QFrame#studioSurfaceCard {{
            background: {surface_hex};
            border: 1px solid {border_hex};
            border-radius: {card_r}px;
        }}
        QWidget#studioTransfersPage QFrame#studioKpiCard {{
            background: {surface_hex};
            border: 1px solid {border_hex};
            border-radius: 12px;
        }}
        QWidget#studioTransfersPage QFrame#studioSplitInspector {{
            background: {surface_hex};
            border: 1px solid {border_strong_hex};
            border-radius: {card_r}px;
        }}
        QWidget#studioTransfersPage QFrame#studioInlineCodeBar,
        QWidget#studioTransfersPage QFrame#studioBulkBar {{
            background: {card2_hex};
            border: 1px solid {accent_hex};
            border-radius: 12px;
        }}
        QWidget#studioTransfersPage QFrame#studioEmptyState {{
            background: transparent;
            border: 1px solid {border_hex};
            border-radius: 12px;
        }}
        QWidget#studioTransfersPage QFrame#studioDialogDivider {{
            background: {divider_hex};
            border: none;
        }}
        QWidget#studioTransfersPage QLineEdit,
        QWidget#studioTransfersPage QPlainTextEdit,
        QWidget#studioTransfersPage QComboBox {{
            background: {input_hex};
            color: {text_fg};
            border: 1px solid {border_hex};
            border-radius: 8px;
            padding: 6px 10px;
            selection-background-color: {sel_hex};
            selection-color: {text_fg};
        }}
        QWidget#studioTransfersPage QLineEdit:focus,
        QWidget#studioTransfersPage QPlainTextEdit:focus,
        QWidget#studioTransfersPage QComboBox:focus {{
            border: 1px solid {accent_hex};
        }}
        QWidget#studioTransfersPage QCheckBox {{
            color: {text_fg};
            spacing: 8px;
        }}
        QWidget#studioTransfersPage QPushButton {{
            background: {card2_hex};
            color: {btn_fg};
            border: 1px solid {border_hex};
            border-radius: 8px;
            padding: {btn_py}px {btn_px}px;
            font-weight: 500;
        }}
        QWidget#studioTransfersPage QPushButton:hover {{
            background: {hover_hex};
            color: {text_fg};
            border-color: {border_strong_hex};
        }}
        QWidget#studioTransfersPage QPushButton:pressed {{
            background: {pressed_hex};
            color: {text_fg};
        }}
        QWidget#studioTransfersPage QPushButton:disabled {{
            background: {card_hex};
            color: {disabled_fg};
            border-color: {border_hex};
        }}
        QWidget#studioTransfersPage QPushButton[tier="primary"] {{
            background: {pri_bg};
            color: {pri_fg};
            border: 1px solid {pri_bg};
            border-radius: 8px;
            font-weight: 600;
        }}
        QWidget#studioTransfersPage QPushButton[tier="primary"]:hover {{
            background: {pri_hover};
            color: {pri_fg};
            border-color: {pri_hover};
        }}
        QWidget#studioTransfersPage QPushButton[tier="primary"]:pressed {{
            background: {pri_pressed};
            color: {pri_fg};
            border-color: {pri_pressed};
        }}
        QWidget#studioTransfersPage QPushButton[tier="ghost"] {{
            background: transparent;
            color: {ghost_fg};
            border: 1px solid transparent;
        }}
        QWidget#studioTransfersPage QPushButton[tier="ghost"]:hover {{
            background: {hover_hex};
            color: {text_fg};
        }}
        QWidget#studioTransfersPage QPushButton[tier="danger"] {{
            background: {err_bg_hex};
            color: {err_on_badge};
            border: 1px solid {err_on_badge};
            font-weight: 600;
        }}
        QWidget#studioTransfersPage QPushButton[pill="true"] {{
            border-radius: 13px;
            padding: {pill_py}px {pill_px}px;
            background: transparent;
            color: {pill_idle_fg};
            border: 1px solid {border_solid_hex};
            font-weight: 500;
        }}
        QWidget#studioTransfersPage QPushButton[pill="true"]:hover {{
            background: {hover_hex};
            color: {text_fg};
            border-color: {accent_hex};
        }}
        QWidget#studioTransfersPage QPushButton[pill="true"]:checked {{
            background: {pri_bg};
            color: {pri_fg};
            border-color: {pri_bg};
            font-weight: 600;
        }}
        QWidget#studioTransfersPage QPushButton[bridge="active"] {{
            color: {btn_fg};
            background: {card2_hex};
            border: 1px solid {border_strong_hex};
            font-weight: 600;
        }}
        QWidget#studioTransfersPage QListView {{
            background: transparent;
            border: none;
            outline: none;
        }}
        """
        if self.styleSheet() != qss:
            self.setStyleSheet(qss)

        self._active_theme_key = studio_theme.name
        if hasattr(self, "delegate") and self.delegate is not None:
            self.delegate.clear_font_cache()
        self._sync_header_icons()
        self._restyle_kpi_cards()

        for seg in (getattr(self, "sub_seg", None), getattr(self, "filter_seg", None)):
            if _is_qt_valid(seg):
                seg._sync_pill(animate=False)
                seg.update()
        for w in (
            getattr(self, "sparkline", None),
            getattr(self, "pause_banner", None),
            getattr(self, "diag_banner", None),
            getattr(self, "_diag_badge", None),
            getattr(self, "inline_code_bar", None),
            getattr(self, "_inline_code_badge", None),
            getattr(self, "bulk_bar", None),
            getattr(self, "_bulk_top_bar", None),
            getattr(self, "_arch_top_bar", None),
            getattr(self, "split_inspector", None),
        ):
            if _is_qt_valid(w):
                w.update()
        if hasattr(self, "list_view") and _is_qt_valid(self.list_view):
            self.list_view.viewport().update()
        if (
            not self._rebuilding_inspector_theme
            and hasattr(self, "split_inspector")
            and _is_qt_valid(self.split_inspector)
            and self.split_inspector.isVisible()
            and self._inspected_task_id
        ):
            inspected = self._host.sched.tasks.get(self._inspected_task_id)
            if inspected is not None:
                self._rebuilding_inspector_theme = True
                try:
                    self.open_inspector(inspected)
                finally:
                    self._rebuilding_inspector_theme = False

    def _on_theme_changed(self, *_args) -> None:
        self.apply_theme()

    def set_filter(self, key: str) -> None:
        if key in self._filter_btns:
            self.filter_seg.set_current(key, emit=False)
        else:
            for k, b in self._filter_btns.items():
                b.setChecked(k == key)
        self._apply_view_filter(lambda: self.model.set_filter(key))
        self.refresh_counts()

    def _on_search_text_edited(self, _text: str) -> None:
        self._search_edit_pending = True
        self._search_debounce_timer.start()

    def _on_search_text_changed(self, text: str) -> None:
        if self._search_edit_pending:
            self._search_edit_pending = False
            return
        if self._search_debounce_timer.isActive():
            self._search_debounce_timer.stop()
        self._apply_view_filter(lambda: self.model.set_search(text))

    def _flush_search_filter(self) -> None:
        if self._shut or not _is_qt_valid(self):
            return
        if self._search_debounce_timer.isActive():
            self._search_debounce_timer.stop()
        self._search_edit_pending = False
        self._apply_view_filter(lambda: self.model.set_search(self.search_box.text()))

    def _apply_view_filter(self, apply) -> None:
        """Change the search/filter, keeping the selection and current task only where still visible."""
        sm = self.list_view.selectionModel()
        sel_ids = {st.id for st in self._selected_tasks()} if sm is not None and sm.hasSelection() else set()
        cur = self.list_view.currentIndex().data(Qt.UserRole) if sm is not None else None
        cur_id = cur.id if cur is not None else ""
        apply()
        if sm is not None:
            sel = QItemSelection()
            cur_idx = QModelIndex()
            for r in range(self.model.rowCount()):
                st = self.model.task_at(r)
                if st is None:
                    continue
                if st.id in sel_ids:
                    idx = self.model.index(r, 0)
                    sel.select(idx, idx)
                if cur_id and st.id == cur_id:
                    cur_idx = self.model.index(r, 0)
            if sel.isEmpty():
                sm.clearSelection()
            else:
                sm.select(sel, QItemSelectionModel.ClearAndSelect)
            sm.setCurrentIndex(cur_idx, QItemSelectionModel.NoUpdate)
            self.list_view.viewport().update()
        self._sync_queue_empty()
        self._update_bulk_bar()

    def _sync_queue_empty(self, total_tasks: int | None = None) -> None:
        is_empty = self.model.rowCount() == 0
        has_any = (len(self._host.sched.tasks) > 0) if total_tasks is None else (total_tasks > 0)
        sig = (is_empty, has_any) if is_empty else (False, False)
        if sig == self._last_empty_sig:
            return
        self._last_empty_sig = sig
        if is_empty:
            if has_any:
                self.queue_empty_state.set_content(
                    "当前筛选条件下无匹配任务",
                    "可以清空搜索框或切回「全部」查看其余队列任务。",
                    icon_name="layers",
                )
            else:
                self.queue_empty_state.set_content(
                    "暂无下载任务",
                    "可粘贴链接开始下载。",
                    icon_name="download",
                )
            self.queue_stack.setCurrentWidget(self.queue_empty_state)
        else:
            self.queue_stack.setCurrentWidget(self.list_view)

    def switch_sub(self, sub: str) -> None:
        self.sub_seg.set_current(sub, emit=False)
        self._on_sub_changed(sub)

    def locate_task(self, task_id: str) -> bool:
        if task_id not in self._host.sched.tasks:
            return False
        self.switch_sub("queue")
        self.search_box.clear()
        self.set_filter("all")
        for row in range(self.model.rowCount()):
            task = self.model.task_at(row)
            if task is not None and task.id == task_id:
                index = self.model.index(row, 0)
                self.list_view.selectionModel().setCurrentIndex(index, QItemSelectionModel.ClearAndSelect)
                self.list_view.scrollTo(index)
                self.list_view.setFocus()
                return True
        return False

    def _on_sub_changed(self, key: str) -> None:
        idx = {"queue": 0, "bulk": 1, "archive": 2}.get(key, 0)
        self.stack.setCurrentIndex(idx)
        self.filter_bar.setVisible(idx == 0)
        if idx != 0:
            self.bulk_bar.hide()
            self._last_bulk_bar_sig = None
        else:
            self._update_bulk_bar()
        if hasattr(self, "_refresh_diag_banner"):
            self._refresh_diag_banner()
        if idx == 1:
            self._bulk_dirty = False
            self.refresh_bulk()
            self._sync_shimmer_state(0)
        elif idx == 2:
            self.refresh_archive()
            self._sync_shimmer_state(0)
        else:
            self._sync_shimmer_state()

    def _task_structure_sig(self, tasks: list[TaskState] | None = None) -> tuple:
        if tasks is None:
            return tuple(
                (tid, st.status, st.login_problem, st.order)
                for tid, st in self._host.sched.tasks.items()
            )
        return tuple((st.id, st.status, st.login_problem, st.order) for st in tasks)

    def _refresh_paused_platforms_snap(self, paused_plats: dict | set | frozenset | None = None) -> frozenset[str]:
        if paused_plats is None:
            sched = getattr(self._host, "sched", None)
            if sched is None:
                snap: frozenset[str] = frozenset()
            else:
                try:
                    raw = sched.paused_platforms() or {}
                    snap = frozenset(raw.keys()) if isinstance(raw, dict) else frozenset(raw)
                except (AttributeError, RuntimeError, TypeError):
                    _log.debug("刷新暂停平台快照失败", exc_info=True)
                    snap = frozenset()
        elif isinstance(paused_plats, dict):
            snap = frozenset(paused_plats.keys())
        else:
            snap = frozenset(paused_plats)
        self._paused_platforms_snap = snap
        if hasattr(self, "delegate") and self.delegate is not None:
            self.delegate.set_paused_platforms(snap)
        return snap

    def _on_tasks_updated(self) -> None:
        if self._shut:
            return
        self._refresh_paused_platforms_snap()
        cur_tasks = list(self._host.sched.tasks.values())
        succeeded_batch = TransfersPage._evaluate_batch_transition(self, cur_tasks)
        if succeeded_batch:
            self._run_post_queue_action(succeeded_batch)
        running_n = sum(1 for t in cur_tasks if t.status == RUNNING)
        self._sync_spark_timer(running_n)
        if not self.isVisible():
            self._refresh_dirty = True
            if self._progress_refresh_timer.isActive():
                self._progress_refresh_timer.stop()
            self._sync_shimmer_state(0)
            return
        struct_sig = self._task_structure_sig(cur_tasks)
        if struct_sig != self._last_task_struct_sig:
            if self._progress_refresh_timer.isActive():
                self._progress_refresh_timer.stop()
            self.refresh()
            return
        if not self._progress_refresh_timer.isActive():
            self._progress_refresh_timer.start()

    def _on_status_changed(self) -> None:
        self._refresh_paused_platforms_snap()
        if not self.isVisible():
            self._paused_dirty = True
            return
        self._refresh_paused_banner()

    def _on_bulk_changed(self) -> None:
        if not self.isVisible() or self.stack.currentIndex() != 1:
            self._bulk_dirty = True
            return
        self.refresh_bulk()

    def refresh(self) -> None:
        if self._shut:
            return
        tasks = list(self._host.sched.tasks.values())
        self._observe_batch_state(tasks)
        if self._progress_refresh_timer.isActive():
            self._progress_refresh_timer.stop()
        self._refresh_dirty = False
        self._paused_dirty = False
        self._last_task_struct_sig = self._task_structure_sig(tasks)

        sm = self.list_view.selectionModel()
        has_sel = sm is not None and sm.hasSelection()
        sel_ids = {st.id for st in self._selected_tasks()} if has_sel else None

        did_reset = self.model.rebuild(tasks)
        if did_reset and sel_ids and self.model.rowCount() > 0:
            sm.blockSignals(True)
            sel = QItemSelection()
            for r in range(self.model.rowCount()):
                st = self.model.task_at(r)
                if st is not None and st.id in sel_ids:
                    idx = self.model.index(r, 0)
                    sel.select(idx, idx)
            if not sel.isEmpty():
                sm.select(sel, QItemSelectionModel.ClearAndSelect)
            sm.blockSignals(False)
            if self.isVisible():
                self.list_view.viewport().update()
        self._sync_queue_empty(total_tasks=len(tasks))
        self.refresh_counts(tasks)
        self._refresh_paused_banner(tasks)
        self._refresh_diag_banner(tasks)
        self._update_bulk_bar()
        running_n = (
            self._last_counts_sig[2]
            if self._last_counts_sig is not None
            else sum(1 for t in tasks if t.status == RUNNING)
        )
        self._sync_shimmer_state(running_n)
        self._sync_spark_timer(running_n)

    def _retry_task_ids(self, task_ids: list[str]) -> None:
        n = self._host.retry_tasks(task_ids)
        self._host.toast_requested.emit(
            f"已重新排队 {n} 个异常任务" if n else "所选异常任务暂无可重入队项"
        )
        self.refresh()

    def _clear_diag_actions(self) -> None:
        while self._diag_actions_row.count():
            it = self._diag_actions_row.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def _refresh_diag_banner(self, tasks: list[TaskState] | None = None) -> None:
        if not hasattr(self, "diag_banner"):
            return
        if self.stack.currentIndex() != 0:
            sig: tuple = ("hidden_tab",)
            self._diag_input_sig = sig
            if sig == self._diag_banner_sig:
                return
            self._diag_banner_sig = sig
            self._clear_diag_actions()
            self.diag_banner.hide()
            return
        ts = list(self._host.sched.tasks.values()) if tasks is None else tasks
        auth_tasks: list[TaskState] = []
        failed_tasks: list[TaskState] = []
        for t in ts:
            if t.status in (NEED_LOGIN, NEED_VERIFY) or t.login_problem in (NEED_LOGIN, NEED_VERIFY):
                auth_tasks.append(t)
            elif t.status == FAILED:
                failed_tasks.append(t)
        if not auth_tasks and not failed_tasks:
            sig = ("empty",)
            self._diag_input_sig = sig
            if sig == self._diag_banner_sig:
                return
            self._diag_banner_sig = sig
            self._clear_diag_actions()
            self.diag_banner.hide()
            return

        input_sig = (
            "active",
            tuple((t.id, t.status, t.login_problem, t.spec.platform, t.spec.url) for t in auth_tasks),
            tuple(
                (
                    t.id,
                    t.spec.platform,
                    t.message,
                    t.error_kind,
                    t.error_reason,
                    t.cur_name,
                    t.folder,
                    t.spec.out_dir,
                )
                for t in failed_tasks
            ),
        )
        if input_sig == self._diag_input_sig:
            return
        self._diag_input_sig = input_sig

        _NETDISK_PLATS = ALL_NETDISK_SET
        dead_tasks = []
        expired_direct_tasks = []
        retry_tasks = []
        for t in failed_tasks:
            msg = f"{getattr(t, 'message', '') or ''} {getattr(t, 'error_kind', '') or ''} {getattr(t, 'error_reason', '') or ''}".lower()
            is_dead_reason = any(k in msg for k in ("失效", "取消", "不存在", "expired", "404", "deleted", "分享已"))
            is_expired_sig = is_expired_cdn_signature_task(t) or (
                is_expired_direct_link_task(t)
                and any(k in msg for k in ("403", "410", "expired", "过期", "签名", "signature", "forbidden", "gone"))
            )
            if is_expired_sig and t.spec.platform not in _NETDISK_PLATS:
                expired_direct_tasks.append(t)
                retry_tasks.append(t)
            elif (t.spec.platform in _NETDISK_PLATS and is_dead_reason) or (is_dead_reason and t.spec.platform == "sites"):
                dead_tasks.append(t)
            else:
                retry_tasks.append(t)

        parts: list[str] = []
        if auth_tasks:
            auth_plats = []
            for t in auth_tasks:
                lbl = PF.label(t.spec.platform) if PF.is_known(t.spec.platform) else t.spec.platform
                if lbl and lbl not in auth_plats:
                    auth_plats.append(lbl)
            parts.append(f"{len(auth_tasks)} 项需刷新登录/验证（{'、'.join(auth_plats[:3])}）")
        if expired_direct_tasks:
            part_bytes_sum = sum(inspect_task_part_resume(t).part_bytes for t in expired_direct_tasks)
            if part_bytes_sum > 0:
                parts.append(f"{len(expired_direct_tasks)} 项直链签名过期可换链续传（已保留 {fmt_bytes(part_bytes_sum)} 分片）")
            else:
                parts.append(f"{len(expired_direct_tasks)} 项直链签名过期可换链续传")
        if dead_tasks:
            parts.append(f"{len(dead_tasks)} 项网盘分享可能已失效")
        plain_retry_tasks = [t for t in retry_tasks if t not in expired_direct_tasks]
        if plain_retry_tasks:
            if len(plain_retry_tasks) == 1:
                single_hint = format_human_error_hint(getattr(plain_retry_tasks[0], "message", "") or "")
                parts.append(single_hint or "1 项网络/解析失败可重试")
            else:
                parts.append(f"{len(plain_retry_tasks)} 项网络/解析失败可重试")

        first_auth = auth_tasks[0] if auth_tasks else None
        auth_sig = (
            (first_auth.id, first_auth.status, first_auth.login_problem, first_auth.spec.platform, first_auth.spec.url)
            if first_auth is not None
            else None
        )
        dead_kw = ""
        if dead_tasks:
            cand_title = str(getattr(dead_tasks[0], "cur_name", "") or "").strip()
            dead_kw = cand_title if cand_title and not cand_title.startswith("http") else _human_task_title(dead_tasks[0])
            if dead_kw.startswith("http") or ("任务" in dead_kw and len(dead_kw) <= 6):
                dead_kw = ""
        expired_ids = tuple(t.id for t in expired_direct_tasks)
        retry_ids = tuple(t.id for t in retry_tasks)
        folder_task = next(
            (t for t in (*failed_tasks, *auth_tasks) if str(getattr(t, "folder", "") or getattr(t.spec, "out_dir", "") or "").strip()),
            None,
        )
        folder_task_id = folder_task.id if folder_task is not None else ""
        sig = (
            "shown",
            len(auth_tasks),
            len(failed_tasks),
            tuple(parts),
            auth_sig,
            bool(dead_tasks),
            dead_kw,
            expired_ids,
            retry_ids,
            folder_task_id,
        )
        if sig == self._diag_banner_sig:
            return
        self._diag_banner_sig = sig

        self._clear_diag_actions()
        self._diag_badge.set_badge(f"{len(auth_tasks) + len(failed_tasks)} 项异常", "err" if failed_tasks else "warn")
        self._diag_lbl.setText("异常原因：" + " · ".join(parts))

        if first_auth is not None:
            btn_auth = QPushButton("去刷新登录", self.diag_banner)
            btn_auth.setProperty("tier", "primary")
            btn_auth.setCursor(Qt.PointingHandCursor)
            def _fix_auth(_checked=False, task=first_auth):
                if task.spec.platform in LOGIN_PLATFORMS or str(task.spec.url or "").startswith(("http://", "https://")):
                    mode = "verify" if (task.status == NEED_VERIFY or task.login_problem == NEED_VERIFY) else "login"
                    self._on_row_action(task, mode)
                else:
                    self.open_accounts_requested.emit(task.spec.platform)
            btn_auth.clicked.connect(_fix_auth)
            self._diag_actions_row.addWidget(btn_auth)

        if expired_direct_tasks:
            btn_rebind = QPushButton("刷新直链续传…", self.diag_banner)
            if not auth_tasks:
                btn_rebind.setProperty("tier", "primary")
            else:
                btn_rebind.setProperty("pill", True)
            btn_rebind.setCursor(Qt.PointingHandCursor)
            first_exp = expired_direct_tasks[0]
            btn_rebind.clicked.connect(lambda _c=False, task=first_exp: self._prompt_rebind_source_url(task))
            self._diag_actions_row.addWidget(btn_rebind)

        if dead_tasks:
            btn_alt = QPushButton("搜源找替代源", self.diag_banner)
            btn_alt.setProperty("pill", True)
            btn_alt.setCursor(Qt.PointingHandCursor)
            btn_alt.clicked.connect(
                lambda _c=False, q=dead_kw: self.search_alt_requested.emit(q) if q else self.open_discover_requested.emit()
            )
            self._diag_actions_row.addWidget(btn_alt)

        if retry_tasks:
            btn_retry = QPushButton(f"重试 {len(retry_tasks)} 项", self.diag_banner)
            if not auth_tasks and not expired_direct_tasks:
                btn_retry.setProperty("tier", "primary")
            else:
                btn_retry.setProperty("pill", True)
            btn_retry.setCursor(Qt.PointingHandCursor)
            ids = list(retry_ids)
            btn_retry.clicked.connect(lambda _c=False, tids=ids: self._retry_task_ids(tids))
            self._diag_actions_row.addWidget(btn_retry)

        if folder_task is not None:
            btn_folder = QPushButton("打开目录", self.diag_banner)
            btn_folder.setProperty("tier", "ghost")
            btn_folder.setCursor(Qt.PointingHandCursor)
            btn_folder.setToolTip("打开输出目录")
            btn_folder.clicked.connect(lambda _c=False, task=folder_task: self._open_task_folder(task))
            self._diag_actions_row.addWidget(btn_folder)

        self.diag_banner.show()

    def _on_banner_global_resume_clicked(self) -> None:
        sched = self._host.sched
        mode = str(getattr(sched, "_global_pause_mode", "") or "")
        global_ids = getattr(sched, "_global_pause_ids", set())
        if mode == "queue_only" and not global_ids and hasattr(sched, "resume_queue_dispatch"):
            self._resume_queue_only()
        else:
            self._resume_all_transfers()

    def _pause_queue_only(self) -> dict:
        sched = self._host.sched
        if hasattr(sched, "pause_queue_dispatch"):
            info = sched.pause_queue_dispatch()
            if hasattr(self._host, "set_paused"):
                self._host.set_paused(True)
            self._host.toast_requested.emit(sched.format_queue_pause_message(info))
        else:
            self._host.set_paused(True)
            info = {"mode": "queue_only", "paused": True, "affected": 0, "queued_held": 0, "running_continuing": 0}
            self._host.toast_requested.emit("已暂停排队调度")
        self.refresh()
        return info

    def _resume_queue_only(self) -> dict:
        sched = self._host.sched
        if hasattr(sched, "resume_queue_dispatch"):
            info = sched.resume_queue_dispatch()
            if hasattr(self._host, "set_paused"):
                self._host.set_paused(False)
            self._host.toast_requested.emit(sched.format_queue_resume_message(info))
        else:
            self._host.set_paused(False)
            info = {"mode": "queue_only", "paused": False, "affected": 0, "released_queued": 0}
            self._host.toast_requested.emit("已继续排队调度")
        self.refresh()
        return info

    def _pause_all_transfers(self) -> dict:
        sched = self._host.sched
        if hasattr(sched, "pause_all"):
            info = sched.pause_all()
            if hasattr(self._host, "set_paused"):
                self._host.set_paused(True)
            self._host.toast_requested.emit(sched.format_pause_all_message(info))
        else:
            self._host.set_paused(True)
            info = {"mode": "all", "paused": True, "affected": 0}
            self._host.toast_requested.emit("已暂停排队调度")
        self.refresh()
        return info

    def _resume_all_transfers(self) -> dict:
        sched = self._host.sched
        if hasattr(sched, "resume_all"):
            info = sched.resume_all()
            if hasattr(self._host, "set_paused"):
                self._host.set_paused(False)
            self._host.toast_requested.emit(sched.format_resume_all_message(info))
        else:
            self._host.set_paused(False)
            info = {"mode": "all", "paused": False, "affected": 0}
            self._host.toast_requested.emit("已恢复下载")
        self.refresh()
        return info

    def _pause_platform_with_feedback(self, platform: str) -> dict:
        sched = self._host.sched
        pname = PF.label(platform) if PF.is_known(platform) else platform
        if hasattr(sched, "pause_platform_detail"):
            detail = sched.pause_platform_detail(platform)
        else:
            n = sched.pause_platform(platform)
            detail = {"platform": platform, "affected": n, "unpausable_count": 0, "unpausable_names": ()}
        un_cnt = int(detail.get("unpausable_count", 0) or 0)
        aff = int(detail.get("affected", 0) or 0)
        raw_names = detail.get("unpausable_names")
        un_names = tuple(raw_names) if isinstance(raw_names, (list, tuple)) else ()
        if un_cnt > 0:
            names = "、".join(str(x) for x in un_names[:2])
            tail = f"：{names}" if names else ""
            self._host.toast_requested.emit(f"已暂停 {pname} 平台 {aff} 项任务；另有 {un_cnt} 项运行中无法暂停{tail}")
        else:
            self._host.toast_requested.emit(f"已暂停 {pname} 平台（影响 {aff} 项任务）")
        self.refresh()
        return detail

    def _resume_platform_with_feedback(self, platform: str) -> dict:
        sched = self._host.sched
        pname = PF.label(platform) if PF.is_known(platform) else platform
        if hasattr(sched, "resume_platform_detail"):
            detail = sched.resume_platform_detail(platform)
        else:
            n = sched.resume_platform(platform)
            detail = {"platform": platform, "affected": n, "resumed_paused": n, "released_queued": 0}
        aff = int(detail.get("affected", 0) or 0)
        self._host.toast_requested.emit(f"已恢复 {pname} 下载（影响 {aff} 项任务）")
        self.refresh()
        return detail

    def _refresh_paused_banner(self, tasks: list[TaskState] | None = None) -> None:
        sched = self._host.sched
        paused_global = bool(sched.paused)
        paused_plats = dict(sched.paused_platforms() or {})
        self._refresh_paused_platforms_snap(paused_plats)

        def _clear_pause_banner() -> None:
            clear_sig = ("clear",)
            if self._paused_banner_sig == clear_sig:
                if self.pause_banner.isVisible():
                    self.pause_banner.hide()
                if self._pause_lbl.text():
                    self._pause_lbl.setText("")
                return
            self._paused_banner_sig = clear_sig
            while self._resume_plat_row.count():
                it = self._resume_plat_row.takeAt(0)
                w = it.widget()
                if w is not None:
                    w.hide()
                    w.setParent(None)
                    w.deleteLater()
            self._pause_lbl.setText("")
            self.pause_banner.hide()

        if not paused_global and not paused_plats:
            _clear_pause_banner()
            return
        ts = list(sched.tasks.values()) if tasks is None else list(tasks)
        single_allow = set(getattr(sched, "_platform_single_allow", ()) or ())
        running_n = sum(1 for t in ts if t.status == RUNNING)
        queued_n = sum(
            1 for t in ts if t.status == QUEUED and (t.spec.platform not in paused_plats or t.id in single_allow)
        )
        paused_tasks_n = sum(1 for t in ts if t.status == PAUSED)
        if running_n == 0 and queued_n == 0 and paused_tasks_n == 0:
            _clear_pause_banner()
            return

        paused_mode = str(getattr(sched, "_global_pause_mode", "") or "")
        sched_tasks = getattr(sched, "tasks", None)
        use_sched_counts = tasks is None or (isinstance(sched_tasks, dict) and len(ts) == len(sched_tasks))
        if use_sched_counts and hasattr(sched, "global_resume_affected_count"):
            global_aff = int(sched.global_resume_affected_count() or 0)
        elif paused_mode == "queue_only":
            global_aff = queued_n
        else:
            global_aff = queued_n + sum(
                1 for t in ts if t.status == PAUSED and t.spec.platform not in paused_plats
            )
        plat_counts = {
            p: (
                int(sched.platform_resume_affected_count(p) or 0)
                if use_sched_counts and hasattr(sched, "platform_resume_affected_count")
                else sum(
                    1
                    for t in ts
                    if t.spec.platform == p
                    and (t.status == PAUSED or (t.status == QUEUED and t.id not in single_allow))
                )
            )
            for p in paused_plats
        }
        show_global_pause = paused_global and (running_n > 0 or queued_n > 0 or global_aff > 0)
        active_paused_plats = {p: cnt for p, cnt in plat_counts.items() if cnt > 0}
        if not show_global_pause and not active_paused_plats:
            _clear_pause_banner()
            return

        sig = (
            show_global_pause,
            paused_mode,
            running_n,
            queued_n,
            global_aff,
            tuple(sorted(active_paused_plats.items())),
        )
        if sig == self._paused_banner_sig:
            return
        self._paused_banner_sig = sig

        while self._resume_plat_row.count():
            it = self._resume_plat_row.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        parts = []
        if show_global_pause:
            if paused_mode == "queue_only" or running_n > 0:
                if running_n > 0:
                    parts.append(f"排队调度已暂停（{queued_n} 项排队等待，{running_n} 项运行中继续传输）")
                else:
                    parts.append(f"排队调度已暂停（{queued_n} 项排队等待）")
                self._resume_q_btn.setText(f"继续排队调度（{global_aff} 项）")
            else:
                parts.append(f"全部传输已暂停（待恢复 {global_aff} 项）")
                self._resume_q_btn.setText(f"全部继续（{global_aff} 项）")
        if active_paused_plats:
            names = [
                f"{PF.label(p) if PF.is_known(p) else p}（{cnt} 项）"
                for p, cnt in active_paused_plats.items()
            ]
            parts.append("已暂停平台：" + "、".join(names))
        self._pause_lbl.setText(" · ".join(parts))
        self._resume_q_btn.setVisible(show_global_pause)
        for p, pcnt in active_paused_plats.items():
            pname = PF.label(p) if PF.is_known(p) else p
            b = QPushButton(f"恢复 {pname}（{pcnt} 项）", self.pause_banner)
            b.setProperty("tier", "primary")
            b.clicked.connect(lambda _c=False, pk=p: self._resume_platform_with_feedback(pk))
            self._resume_plat_row.addWidget(b)
            b.show()
        self.pause_banner.show()

    def refresh_counts(self, tasks: list[TaskState] | None = None) -> None:
        ts = list(self._host.sched.tasks.values()) if tasks is None else tasks
        attn = run = q = done = 0
        for t in ts:
            st = t.status
            if st in ACTION_STATUSES or t.login_problem in (NEED_LOGIN, NEED_VERIFY):
                attn += 1
            if st == RUNNING:
                run += 1
            elif st in (QUEUED, PAUSED):
                q += 1
            elif st in (DONE, CANCELED):
                done += 1
        counts_sig = (len(ts), attn, run, q, done)
        if counts_sig == self._last_counts_sig:
            return
        self._last_counts_sig = counts_sig
        new_labels = {
            "all": f"全部 ({len(ts)})",
            "attention": f"需处理 ({attn})",
            "running": f"下载中 ({run})",
            "queued": f"排队 ({q})",
            "done": f"已完成 ({done})",
        }
        for key, lbl in new_labels.items():
            if self._last_filter_labels.get(key) != lbl:
                self._last_filter_labels[key] = lbl
                self.filter_seg.set_label(key, lbl)

    def _selected_tasks(self) -> list[TaskState]:
        out = []
        seen: set[str] = set()
        for idx in self.list_view.selectionModel().selectedIndexes():
            st = idx.data(Qt.UserRole)
            if st is not None and st.id not in seen:
                seen.add(st.id)
                out.append(st)
        return out

    def _toggle_multi_select(self, checked: bool) -> None:
        self.delegate.set_multi_select(checked)
        self.multi_select_btn.setProperty("bridge", "active" if checked else "")
        self.multi_select_btn.style().unpolish(self.multi_select_btn)
        self.multi_select_btn.style().polish(self.multi_select_btn)
        self.list_view.viewport().update()
        self._update_bulk_bar()

    def _toggle_index_selection(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        sm = self.list_view.selectionModel()
        sm.select(index, QItemSelectionModel.Toggle)
        sm.setCurrentIndex(index, QItemSelectionModel.NoUpdate)
        self.list_view.viewport().update()

    def _select_all_tasks(self) -> None:
        n = self.model.rowCount()
        if n <= 0:
            return
        sm = self.list_view.selectionModel()
        sel = QItemSelection(self.model.index(0, 0), self.model.index(n - 1, 0))
        sm.select(sel, QItemSelectionModel.ClearAndSelect)
        self.list_view.viewport().update()

    def _toggle_select_all_tasks(self) -> None:
        n = self.model.rowCount()
        if n <= 0:
            return
        if len(self._selected_tasks()) >= n:
            self._clear_selection()
        else:
            self._select_all_tasks()

    def _clear_selection(self) -> None:
        self.list_view.selectionModel().clearSelection()
        if hasattr(self, "multi_select_btn") and self.multi_select_btn.isChecked():
            self.multi_select_btn.setChecked(False)
        self.list_view.viewport().update()

    def _update_bulk_bar(self) -> None:
        sm = self.list_view.selectionModel()
        sel_n = len(self._selected_tasks()) if (sm is not None and sm.hasSelection()) else 0
        in_queue = self.stack.currentIndex() == 0
        multi_on = hasattr(self, "multi_select_btn") and self.multi_select_btn.isChecked()
        n = self.model.rowCount()
        sig = (in_queue, sel_n, multi_on, n)
        if sig == self._last_bulk_bar_sig:
            return
        self._last_bulk_bar_sig = sig
        show = in_queue and (sel_n >= 1 or multi_on)
        self.bulk_bar.setVisible(show)
        if show:
            if sel_n:
                self.sel_count_lbl.setText(f"已选中 {sel_n} 个任务")
            else:
                self.sel_count_lbl.setText("多选模式 · 点击任务卡片或左侧复选框勾选")
        if hasattr(self, "select_all_btn"):
            self.select_all_btn.setText("取消全选" if n > 0 and sel_n >= n else "全选")

    def _pause_selected(self) -> None:
        sel = self._selected_tasks()
        paused_n = 0
        unpausable: list[str] = []
        for st in sel:
            was_running = st.status == RUNNING
            if self._host.sched.pause(st.id):
                paused_n += 1
            elif was_running:
                unpausable.append(str(st.cur_name or st.spec.url or st.id))
        if unpausable:
            preview = "、".join(unpausable[:2])
            self._host.toast_requested.emit(f"已暂停 {paused_n} 项任务；{len(unpausable)} 项运行中无法暂停：{preview}")
        elif paused_n:
            self._host.toast_requested.emit(f"已暂停 {paused_n} 项任务")
        self.refresh()

    def _resume_selected(self) -> None:
        resumed_n = 0
        for st in self._selected_tasks():
            if self._host.sched.resume(st.id):
                resumed_n += 1
        if resumed_n:
            self._host.toast_requested.emit(f"已继续 {resumed_n} 项任务")
        self.refresh()

    def _retry_selected(self) -> None:
        self._host.retry_tasks([st.id for st in self._selected_tasks()])

    def _remove_one_task(self, st: TaskState) -> None:
        if st is None:
            return
        self._host.remove_tasks([st.id])
        self._host.toast_requested.emit("已从队列删除该任务")
        self.refresh()

    def _remove_selected(self) -> None:
        sel = self._selected_tasks()
        if not sel:
            return
        self._host.remove_tasks([st.id for st in sel])
        self._host.toast_requested.emit(f"已从队列删除 {len(sel)} 个任务")
        self.refresh()

    def _on_queue_context_menu(self, pos) -> None:
        idx = self.list_view.indexAt(pos)
        if not idx.isValid():
            return
        st = idx.data(Qt.UserRole)
        if st is None:
            return
        sm = self.list_view.selectionModel()
        if not sm.isSelected(idx):
            sm.select(idx, QItemSelectionModel.ClearAndSelect)
        sel = self._selected_tasks()
        n = len(sel)
        m = QMenu(self)
        m.setAttribute(Qt.WA_DeleteOnClose, True)
        if n == 1:
            m.addAction("查看详情与日志", lambda: self.open_inspector(st))
            if st.spec.url.startswith(("http://", "https://")):
                if st.spec.platform != "bt" and st.status != DONE:
                    m.addAction("刷新直链续传…", lambda task=st: self._prompt_rebind_source_url(task))
                m.addAction("用网页嗅探", lambda: self._on_row_action(st, "sniff_takeover"))
                m.addAction("复制链接", lambda: (QGuiApplication.clipboard().setText(st.spec.url), self._host.toast_requested.emit("已复制任务链接")))
            if st.folder and os.path.exists(st.folder):
                m.addAction("打开下载目录", lambda: self._on_row_action(st, "folder"))
            m.addSeparator()
        m.addAction(f"重试所选 ({n})" if n > 1 else "重试任务", self._retry_selected)
        m.addAction(f"暂停所选 ({n})" if n > 1 else "暂停任务", self._pause_selected)
        m.addAction(f"继续所选 ({n})" if n > 1 else "继续任务", self._resume_selected)
        if st.spec.platform != "bt":
            paused_plats = self._host.sched.paused_platforms()
            if st.spec.platform in paused_plats:
                rcnt = (
                    self._host.sched.platform_resume_affected_count(st.spec.platform)
                    if hasattr(self._host.sched, "platform_resume_affected_count")
                    else 0
                )
                m.addAction(
                    f"恢复整个平台：{platform_text(st)}（{rcnt} 项）",
                    lambda pk=st.spec.platform: self._resume_platform_with_feedback(pk),
                )
            else:
                pcnt = (
                    self._host.sched.platform_pause_affected_count(st.spec.platform)
                    if hasattr(self._host.sched, "platform_pause_affected_count")
                    else 0
                )
                m.addAction(
                    f"暂停整个平台：{platform_text(st)}（{pcnt} 项）",
                    lambda pk=st.spec.platform: self._pause_platform_with_feedback(pk),
                )
        m.addAction("置顶优先", self._prioritize_selected_front)
        m.addAction("移至队尾", self._prioritize_selected_back)
        m.addSeparator()
        m.addAction("全选当前列表 (Ctrl+A)", self._select_all_tasks)
        m.addAction("取消选择", self._clear_selection)
        m.addSeparator()
        m.addAction(f"删除所选 ({n}) (Del)" if n > 1 else "从队列删除 (Del)", self._remove_selected)
        try:
            m.exec(self.list_view.viewport().mapToGlobal(pos))
        finally:
            _safe_delete_later(m)

    def _mark_host_tasks_dirty(self) -> None:
        if hasattr(self._host, "mark_tasks_dirty"):
            try:
                self._host.mark_tasks_dirty()
            except (OSError, RuntimeError, TypeError, ValueError):
                _log.debug("标记宿主任务脏状态失败", exc_info=True)
        elif hasattr(self._host, "_tasks_dirty"):
            self._host._tasks_dirty = True

    def _move_queue_priority(self, st: TaskState, *, front: bool, notify: bool = True) -> None:
        if st is None:
            return
        if front:
            self._host.sched.move_to_front([st.id])
        else:
            self._host.sched.move_to_back([st.id])
        self._mark_host_tasks_dirty()
        if notify:
            self._host.toast_requested.emit("已置顶优先下载" if front else "已移至队列末尾")
        self.refresh()

    def _prioritize_selected(self, *, front: bool) -> None:
        sm = self.list_view.selectionModel()
        rows = sorted({idx.row() for idx in sm.selectedIndexes()}) if sm is not None else []
        ids: list[str] = []
        for row in rows:
            st = self.model.task_at(row)
            if st is not None and st.status == QUEUED and st.id not in ids:
                ids.append(st.id)
        if not ids:
            if rows:
                self._host.toast_requested.emit("所选任务均不在排队中，无法调整顺序")
            return
        moved = (self._host.sched.move_to_front if front else self._host.sched.move_to_back)(ids) or []
        if moved:
            self._mark_host_tasks_dirty()
        label = "已置顶优先下载" if front else "已移至队列末尾"
        self._host.toast_requested.emit(f"{label}（{len(moved)} 项）" if len(moved) > 1 else label)
        self.refresh()

    def _prioritize_selected_front(self) -> None:
        self._prioritize_selected(front=True)

    def _prioritize_selected_back(self) -> None:
        self._prioritize_selected(front=False)

    def _retry_failed(self) -> None:
        n = self._host.retry_all_failed()
        self._host.toast_requested.emit(f"已重新排队 {n} 个异常任务" if n else "没有待重试的异常任务")

    def _clear_finished(self) -> None:
        n = self._host.clear_finished()
        self._host.toast_requested.emit(f"已移出 {n} 条已完成/取消任务" if n else "没有可清理的任务")

    def _on_row_action(self, st: TaskState, key: str) -> None:
        if key == "login":
            if st.spec.platform in LOGIN_PLATFORMS:
                dlg = LoginBrowser(st.spec.platform, self, self._host.s, verify=False)
                if isinstance(dlg, QDialog):
                    dlg.setAttribute(Qt.WA_DeleteOnClose, True)
                try:
                    res = dlg.exec()
                    saved = res == QDialog.Accepted or getattr(dlg, "result", "") == "saved"
                finally:
                    _safe_delete_later(dlg)
                self._host.refresh_queued_specs()
                if saved:
                    if self._host._bulk_dispatcher is not None:
                        try:
                            self._host._bulk_dispatcher.login_saved(st.spec.platform)
                        except (sqlite3.Error, OSError, RuntimeError, TypeError, ValueError, AttributeError):
                            _log.debug("通知批量调度登录已保存失败: %s", st.spec.platform, exc_info=True)
                    n = self._host.retry_tasks([st.id])
                    if n:
                        self._host.toast_requested.emit("登录已刷新，已自动重新排队续传")
            elif st.spec.url.startswith(("http://", "https://")):
                self.open_in_sniff_requested.emit(st.spec.url)
        elif key == "verify":
            if st.spec.platform in LOGIN_PLATFORMS:
                dlg = LoginBrowser(st.spec.platform, self, self._host.s, verify=True, target_url=st.spec.url)
                if isinstance(dlg, QDialog):
                    dlg.setAttribute(Qt.WA_DeleteOnClose, True)
                try:
                    res = dlg.exec()
                    ok = res == QDialog.Accepted or getattr(dlg, "result", "") in ("saved", "verified")
                finally:
                    _safe_delete_later(dlg)
                self._host.refresh_queued_specs()
                if ok:
                    n = self._host.retry_tasks([st.id])
                    if n:
                        self._host.toast_requested.emit("验证完成，已恢复下载")
            elif st.spec.url.startswith(("http://", "https://")):
                self.open_in_sniff_requested.emit(st.spec.url)
        elif key == "code":
            self._open_inline_code_bar(st)
        elif key == "sniff_takeover":
            from ...engines.netdisk import pwd_from_query
            pwd = pwd_from_query(st.spec.url) or ""
            self.open_in_sniff_requested.emit(st.spec.url)
            if pwd:
                self._host.toast_requested.emit(f"已打开网页，提取码：{pwd}")
        elif key == "folder":
            target = st.folder if st.folder and os.path.exists(st.folder) else self._host.s.out_dir
            if target:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
        elif key == "pause":
            was_running = st.status == RUNNING
            if self._host.sched.pause(st.id):
                self._host.toast_requested.emit("已暂停 1 项任务")
            elif was_running:
                self._host.toast_requested.emit("该运行任务当前无法暂停")
        elif key == "resume":
            if self._host.sched.resume(st.id):
                if st.spec.platform in self._host.sched.paused_platforms():
                    self._host.toast_requested.emit(f"已单独继续 1 项任务（{platform_text(st)} 平台仍保持暂停）")
                else:
                    self._host.toast_requested.emit("已继续 1 项任务")
        elif key == "resume_platform":
            self._resume_platform_with_feedback(st.spec.platform)
        elif key in ("rebind_url", "refresh_url"):
            self._prompt_rebind_source_url(st)
            return
        elif key == "retry":
            self._host.retry_tasks([st.id])
        self.refresh()

    def open_inspector(self, st: TaskState | None) -> None:
        if st is None:
            return
        panel = QWidget()
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        def _add_divider() -> None:
            div = QFrame(panel)
            div.setObjectName("studioDialogDivider")
            div.setFixedHeight(1)
            lay.addWidget(div)

        t_lbl = QLabel(st.cur_name or st.spec.url, panel)
        t_lbl.setWordWrap(True)
        t_lbl.setProperty("role", "section")
        lay.addWidget(t_lbl)

        url_lbl = QLabel(st.spec.url, panel)
        url_lbl.setWordWrap(True)
        url_lbl.setProperty("role", "muted")
        lay.addWidget(url_lbl)

        if st.status in (FAILED, NEED_LOGIN, NEED_VERIFY) or st.login_problem in (NEED_LOGIN, NEED_VERIFY):
            human_hint = format_human_error_hint(getattr(st, "message", "") or "") or status_label(st)
            diag_box = QFrame(panel)
            diag_box.setObjectName("studioSurfaceCard")
            dbox_lay = QVBoxLayout(diag_box)
            dbox_lay.setContentsMargins(10, 8, 10, 8)
            dbox_lay.setSpacing(6)
            dbox_head = QHBoxLayout()
            dbox_head.setContentsMargins(0, 0, 0, 0)
            dbox_head.setSpacing(6)
            dbox_badge = _TransfersStatusBadge("故障诊断", "err" if st.status == FAILED else "warn", diag_box)
            dbox_head.addWidget(dbox_badge)
            dbox_head.addStretch(1)
            dbox_lay.addLayout(dbox_head)
            hint_lbl = QLabel(human_hint, diag_box)
            hint_lbl.setObjectName("transfersErrorHintLbl")
            hint_lbl.setWordWrap(True)
            hint_lbl.setTextFormat(Qt.PlainText)
            hint_lbl.setProperty("role", "err" if st.status == FAILED else "warn")
            dbox_lay.addWidget(hint_lbl)
            part_snap = inspect_task_part_resume(st)
            if part_snap.complete_file_exists:
                part_lbl = QLabel("目标完整文件已存在，刷新续传不会静默覆盖", diag_box)
                part_lbl.setObjectName("transfersPartStatusLbl")
                part_lbl.setWordWrap(True)
                part_lbl.setTextFormat(Qt.PlainText)
                part_lbl.setProperty("role", "warn")
                dbox_lay.addWidget(part_lbl)
            elif part_snap.part_exists and part_snap.part_bytes > 0:
                tot_note = f" / {fmt_bytes(part_snap.expected_total)}" if part_snap.expected_total else ""
                part_lbl = QLabel(f"已保留 .part 断点分片：{fmt_bytes(part_snap.part_bytes)}{tot_note}", diag_box)
                part_lbl.setObjectName("transfersPartStatusLbl")
                part_lbl.setWordWrap(True)
                part_lbl.setTextFormat(Qt.PlainText)
                part_lbl.setProperty("role", "muted")
                dbox_lay.addWidget(part_lbl)
            lay.addWidget(diag_box)

        # Inline netdisk access code quick-fix (flat section with hairline divider)
        if st.spec.platform in ALL_NETDISK_SET:
            _add_divider()
            code_lbl = QLabel("网盘提取码", panel)
            code_lbl.setProperty("role", "muted")
            lay.addWidget(code_lbl)
            crow = QHBoxLayout()
            crow.setSpacing(6)
            code_in = QLineEdit(panel)
            code_in.setAccessibleName("网盘提取码")
            apply_btn = QPushButton("应用并重试", panel)
            apply_btn.setProperty("tier", "primary")
            apply_btn.clicked.connect(lambda: self._apply_netdisk_code(st, code_in.text().strip()))
            crow.addWidget(code_in, 1)
            crow.addWidget(apply_btn)
            lay.addLayout(crow)

        # Action section (flat, hairline-divided; compact 3-button primary row fits 328px cleanly)
        _add_divider()
        if st.status == PAUSED:
            res_btn = QPushButton("继续下载", panel)
            res_btn.setProperty("tier", "primary")
            res_btn.clicked.connect(lambda _c=False, task=st: self._on_row_action(task, "resume"))
            lay.addWidget(res_btn)

        row1 = QHBoxLayout()
        row1.setSpacing(6)
        r_btn = QPushButton("重试", panel)
        r_btn.setObjectName("transfersInspectorRetryBtn")
        r_btn.setToolTip("重试该任务")
        r_btn.clicked.connect(lambda _c=False, task=st: (self._host.retry_tasks([task.id]), self.refresh()))
        o_btn = QPushButton("打开目录", panel)
        o_btn.setObjectName("transfersInspectorOpenDirBtn")
        o_btn.setToolTip("打开输出目录")
        o_btn.clicked.connect(lambda: self._on_row_action(st, "folder"))
        del_btn = QPushButton("移除", panel)
        del_btn.setProperty("tier", "danger")

        def _remove_from_inspector():
            self._remove_one_task(st)
            if self._inspected_task_id == st.id:
                self.hide_split_inspector()
            win = self.window()
            if hasattr(win, "drawer"):
                win.drawer.dismiss()
                win.drawer.clear_body()

        del_btn.clicked.connect(_remove_from_inspector)
        row1.addWidget(r_btn, 1)
        row1.addWidget(o_btn, 1)
        row1.addWidget(del_btn, 1)
        lay.addLayout(row1)

        hist = getattr(st, "result_history", None)
        if hist is not None and getattr(hist, "records", ()):
            owner_ref = ResultOwnerRef.capture(st)
            res_hist_btn = QPushButton("查看下载结果…", panel)
            res_hist_btn.clicked.connect(lambda _c=False, task=st, ref=owner_ref: self._open_task_results(task, ref))
            lay.addWidget(res_hist_btn)
        if st.spec.url.startswith(("http://", "https://")):
            if st.spec.platform != "bt" and st.status != DONE:
                rebind_btn = QPushButton("刷新直链续传…", panel)
                rebind_btn.setObjectName("transfersRebindUrlBtn")
                rebind_btn.setToolTip("替换过期直链并保留分片续传")
                if is_expired_direct_link_task(st) or is_expired_cdn_signature_task(st):
                    rebind_btn.setProperty("tier", "primary")
                rebind_btn.clicked.connect(lambda _c=False, task=st: self._prompt_rebind_source_url(task))
                lay.addWidget(rebind_btn)
            sn_btn = QPushButton("用网页嗅探", panel)
            sn_btn.setToolTip("在网页点击免费下载，转入传输")
            sn_btn.clicked.connect(lambda _c=False, u=st.spec.url: self.open_in_sniff_requested.emit(u))
            lay.addWidget(sn_btn)
        if st.spec.platform in ALL_NETDISK_SET and st.status == FAILED:
            alt_kw = self._alt_search_keyword(st)
            if alt_kw:
                alt_btn = QPushButton("换其他网盘源（免登优先）", panel)
                alt_btn.setProperty("tier", "primary")
                alt_btn.setToolTip(f"搜索「{alt_kw}」的替代源")
                alt_btn.clicked.connect(lambda _c=False, k=alt_kw: self.search_alt_requested.emit(k))
                lay.addWidget(alt_btn)
        if st.spec.url.startswith(("http://", "https://", "magnet:?")):
            th_row = QHBoxLayout()
            th_row.setSpacing(6)
            th_open = QPushButton("交给系统迅雷", panel)
            th_open.clicked.connect(lambda _c=False, u=st.spec.url: self._handoff_thunder(u, copy_only=False))
            th_copy = QPushButton("复制 thunder://", panel)
            th_copy.setProperty("tier", "ghost")
            th_copy.clicked.connect(lambda _c=False, u=st.spec.url: self._handoff_thunder(u, copy_only=True))
            th_row.addWidget(th_open)
            th_row.addWidget(th_copy)
            lay.addLayout(th_row)
        if st.status in (QUEUED, PAUSED):
            pr_row = QHBoxLayout()
            pr_row.setSpacing(6)
            top_b = QPushButton("置顶优先下载", panel)
            top_b.clicked.connect(lambda _c=False, task=st: self._move_queue_priority(task, front=True))
            bot_b = QPushButton("移至队尾", panel)
            bot_b.setProperty("tier", "ghost")
            bot_b.clicked.connect(lambda _c=False, task=st: self._move_queue_priority(task, front=False))
            pr_row.addWidget(top_b)
            pr_row.addWidget(bot_b)
            lay.addLayout(pr_row)
        if st.status == DONE:
            from ...core.archive_extract import detect_split_archive_group, find_extractable_archive

            owned_files = self._collect_task_owned_artifacts(st, list(self._host.sched.tasks.values()))
            arc_path = None
            for owned_fp in owned_files:
                arc_path = find_extractable_archive(owned_fp, strict=True)
                if arc_path is not None:
                    break
            if arc_path is not None:
                split_grp = detect_split_archive_group(arc_path)
                if split_grp is not None and split_grp.missing_volumes:
                    uz_label = f"分卷缺失（缺 {len(split_grp.missing_volumes)} 个）：{arc_path.name}"
                else:
                    uz_label = f"解压：{arc_path.name}"
                uz_btn = QPushButton(uz_label, panel)
                uz_btn.setProperty("tier", "primary")
                uz_btn.clicked.connect(lambda _c=False, zp=arc_path, task=st: self._extract_zip_task(zp, task=task))
                lay.addWidget(uz_btn)
                trash_cb = QCheckBox("解压成功后将原压缩包移入回收站", panel)
                trash_cb.setChecked(self.trash_after_unpack_cb.isChecked())
                trash_cb.toggled.connect(self.trash_after_unpack_cb.setChecked)
                lay.addWidget(trash_cb)
            done_file = self._locate_done_file(st)
            if done_file is not None:
                sha_btn = QPushButton("计算 SHA-256 校验值并复制", panel)
                sha_btn.clicked.connect(lambda _c=False, fp=done_file: self._compute_sha256_file(fp))
                lay.addWidget(sha_btn)
                if done_file.suffix.lower() in (".mkv", ".ts", ".flv", ".webm", ".avi", ".mov", ".mp4"):
                    ff_row = QHBoxLayout()
                    ff_row.setSpacing(6)
                    if done_file.suffix.lower() != ".mp4":
                        remux_b = QPushButton("FFmpeg 无损封装 MP4", panel)
                        remux_b.clicked.connect(lambda _c=False, fp=done_file: self._ffmpeg_remux(fp))
                        ff_row.addWidget(remux_b)
                    aud_b = QPushButton("提取音轨 (.mp3)", panel)
                    aud_b.clicked.connect(lambda _c=False, fp=done_file: self._ffmpeg_extract_audio(fp))
                    ff_row.addWidget(aud_b)
                    lay.addLayout(ff_row)
                if done_file.suffix.lower() in (".mp3", ".m4a", ".flac"):
                    tag_b = QPushButton("写入音轨标题 / 歌手标签…", panel)
                    tag_b.clicked.connect(lambda _c=False, fp=done_file, task=st: self._ffmpeg_tag_audio(fp, task))
                    lay.addWidget(tag_b)
            if st.folder and Path(st.folder).is_dir():
                ren_btn = QPushButton("剧集批量规范重命名预览…", panel)
                ren_btn.hide()
                ren_btn.clicked.connect(lambda _c=False, fd=st.folder: self._preview_episode_rename(fd))
                lay.addWidget(ren_btn)
                self._probe_inspector_episode_renames(st.folder, ren_btn)

        if st.spec.platform != "bt":
            plat_row = QHBoxLayout()
            paused_map = self._host.sched.paused_platforms()
            is_pp = st.spec.platform in paused_map
            if is_pp:
                p_cnt = (
                    self._host.sched.platform_resume_affected_count(st.spec.platform)
                    if hasattr(self._host.sched, "platform_resume_affected_count")
                    else 0
                )
                p_lbl = f"恢复平台 ({platform_text(st)})（{p_cnt} 项）"
            else:
                p_cnt = (
                    self._host.sched.platform_pause_affected_count(st.spec.platform)
                    if hasattr(self._host.sched, "platform_pause_affected_count")
                    else 0
                )
                p_lbl = f"暂停平台 ({platform_text(st)})（{p_cnt} 项）"
            p_btn = QPushButton(p_lbl, panel)
            p_btn.clicked.connect(
                lambda: (
                    self._resume_platform_with_feedback(st.spec.platform)
                    if is_pp
                    else self._pause_platform_with_feedback(st.spec.platform),
                    self.open_inspector(st),
                )
            )
            plat_row.addWidget(p_btn)
            lay.addLayout(plat_row)

        # Logs viewer with redacted copy
        _add_divider()
        log_head = QHBoxLayout()
        log_head.addWidget(QLabel("任务运行日志", panel))
        log_head.addStretch(1)
        copy_log_btn = QPushButton("脱敏复制", panel)
        copy_log_btn.setProperty("tier", "ghost")
        log_head.addWidget(copy_log_btn)
        lay.addLayout(log_head)

        log_box = QPlainTextEdit(panel)
        log_box.setObjectName("transfersInspectorLogBox")
        log_box.setReadOnly(True)
        log_box.setMinimumHeight(240)
        raw_lines = [f"[{tm}] [{lvl}] {msg}" for tm, lvl, msg in list(getattr(st, "logs", ()) or ())]
        if st.message:
            raw_lines.append(f"[STATE] {st.message}")
        log_text = "\n".join(raw_lines) if raw_lines else "（暂无日志输出）"
        log_box.setPlainText(log_text)
        copy_log_btn.clicked.connect(
            lambda: (QGuiApplication.clipboard().setText(D.scrub_text(log_text)), self._host.toast_requested.emit("已复制脱敏日志"))
        )
        lay.addWidget(log_box)
        title_txt = f"任务详情 · {platform_text(st)}"
        if self.width() >= 1240:
            self._inspected_task_id = st.id
            self._split_title.setText(title_txt)
            old_w = self._split_scroll.takeWidget()
            if old_w is not None:
                old_w.deleteLater()
            self._split_scroll.setWidget(panel)
            self.split_inspector.show()
        else:
            self.hide_split_inspector()
            self.inspect_requested.emit(title_txt, panel)

    def hide_split_inspector(self) -> None:
        self._inspected_task_id = ""
        if hasattr(self, "split_inspector"):
            self.split_inspector.hide()
            old_w = self._split_scroll.takeWidget()
            if old_w is not None:
                old_w.deleteLater()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if hasattr(self, "split_inspector") and self.split_inspector.isVisible() and self.width() < 1240:
            self.hide_split_inspector()

    def _open_inline_code_bar(self, st: TaskState) -> None:
        self._inline_code_task_id = st.id
        name = str(st.cur_name or getattr(st.spec, "url", "") or st.id).strip()
        if len(name) > 48:
            name = name[:45] + "…"
        self._inline_code_lbl.setText(f"[{platform_text(st)}] {name}")
        self.inline_code_edit.clear()
        self.inline_code_bar.show()
        self.inline_code_edit.setFocus()

    def _submit_inline_code(self) -> None:
        code = self.inline_code_edit.text().strip()
        tid = self._inline_code_task_id
        st = self._host.sched.tasks.get(tid) if tid else None
        if st is None or not code:
            if not code:
                self._host.toast_requested.emit("请输入提取码后再重试")
            return
        self.inline_code_bar.hide()
        self._apply_netdisk_code(st, code)

    def _inspect_current_row(self) -> None:
        idx = self.list_view.currentIndex()
        st = idx.data(Qt.UserRole) if idx.isValid() else None
        if st is not None:
            self.open_inspector(st)

    def _toggle_selected_pause(self) -> None:
        sel = self._selected_tasks()
        if not sel:
            idx = self.list_view.currentIndex()
            st = idx.data(Qt.UserRole) if idx.isValid() else None
            sel = [st] if st is not None else []
        if not sel:
            return
        for st in sel:
            if st.status == PAUSED:
                self._host.sched.resume(st.id)
            elif st.status in (RUNNING, QUEUED):
                self._host.sched.pause(st.id)
        self.refresh()

    def _open_task_folder(self, st: TaskState) -> None:
        if st is None:
            return
        folder = str(getattr(st, "folder", "") or getattr(st.spec, "out_dir", "") or "").strip()
        if folder and os.path.exists(folder):
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
        else:
            self._host.toast_requested.emit("当前任务输出目录尚未生成或已被移除")

    def _open_task_results(self, st: TaskState, owner_ref: ResultOwnerRef) -> None:
        with self._host.sched._lock:
            current = self._host.sched.tasks.get(st.id)
            if current is not st or not owner_ref.matches(current):
                self._host.toast_requested.emit("该任务已变更或移除，详情视图已失效")
                return
        if getattr(self, "_result_probe_ctrl", None) is None:
            job = getattr(self._host.sched, "_job", None)
            self._result_probe_ctrl = ResultProbeController(self, job=job)
        if getattr(self, "_result_reveal_ctrl", None) is None:
            job = getattr(self._host.sched, "_job", None)
            self._result_reveal_ctrl = ResultRevealController(self, job=job)
        dlg = TaskResultDialog(
            self._host.sched,
            self._result_probe_ctrl,
            self,
            reveal_controller=self._result_reveal_ctrl,
        )
        if isinstance(dlg, QDialog):
            dlg.setAttribute(Qt.WA_DeleteOnClose, True)
            dlg.finished.connect(dlg.deleteLater)
        if dlg.show_task(st, expected_ref=owner_ref):
            dlg.show()
            dlg.raise_()
        else:
            dlg.close()
            _safe_delete_later(dlg)

    def _apply_netdisk_code(self, st: TaskState, code: str) -> None:
        if not code:
            return
        from ...core.input_analysis import apply_netdisk_code

        sched = self._host.sched
        lock = getattr(sched, "_lock", None)
        if lock is not None:
            with lock:
                st.spec.url = apply_netdisk_code(st.spec.url, code)
        else:
            st.spec.url = apply_netdisk_code(st.spec.url, code)
        reindex_fn = getattr(sched, "reindex_task", None)
        if callable(reindex_fn):
            try:
                reindex_fn(st.id)
            except (KeyError, RuntimeError, TypeError, ValueError):
                _log.debug("更新提取码后重建任务索引失败: %s", st.id, exc_info=True)
        self._mark_host_tasks_dirty()
        n = self._host.retry_tasks([st.id])
        self._host.toast_requested.emit(
            "已写入提取码并重新加入下载队列" if n else "已更新提取码（任务当前状态未重试，请手动点击重试）"
        )
        self.refresh()

    def rebind_task_source_url(
        self,
        task_id: str,
        new_url: str,
        *,
        raise_on_error: bool = False,
        verify_range: bool = False,
        fetcher=None,
    ) -> bool:
        """Validate *new_url* and rebind *task_id* in-place while retaining its output path & ``.part`` resume file.

        Never silently overwrites an existing complete file at the task's target path, and when
        ``verify_range=True`` (or *fetcher* is supplied) verifies HTTP ``Content-Range`` offset alignment
        against the retained ``.part`` byte count before rebinding.
        """
        sched = self._host.sched
        cur_st = sched.tasks.get(task_id) if isinstance(getattr(sched, "tasks", None), dict) else None
        if cur_st is not None:
            snap = inspect_task_part_resume(cur_st)
            if snap.complete_file_exists:
                msg = "目标目录已存在同名完整文件，已保护原文件未覆盖"
                self._host.toast_requested.emit(msg)
                if raise_on_error:
                    raise FileExistsError(msg)
                return False
            if (verify_range or fetcher is not None) and snap.part_exists and snap.part_bytes > 0:
                from ...core.task_state import validate_rebind_source_url

                try:
                    clean_probe_url = validate_rebind_source_url(new_url)
                except ValueError as exc:
                    self._host.toast_requested.emit(f"刷新直链失败：{exc}")
                    if raise_on_error:
                        raise
                    return False
                probe_headers = {"Range": f"bytes={snap.part_bytes}-{snap.part_bytes}"}
                own_sess = None
                resp_obj = None
                try:
                    if fetcher is None:
                        import requests

                        own_sess = requests.Session()
                        own_sess.trust_env = False
                        resp_obj = own_sess.get(clean_probe_url, headers=probe_headers, stream=True, timeout=15)
                    elif hasattr(fetcher, "get"):
                        resp_obj = fetcher.get(clean_probe_url, headers=probe_headers, stream=True, timeout=15)
                    else:
                        resp_obj = fetcher(clean_probe_url, probe_headers)
                    status_code = int(getattr(resp_obj, "status_code", 0) or 0)
                    r_hdrs = getattr(resp_obj, "headers", None)
                    cr_val = r_hdrs.get("Content-Range") if hasattr(r_hdrs, "get") else None
                    verdict = verify_content_range_for_append(
                        status_code,
                        cr_val,
                        snap.part_bytes,
                        expected_total=snap.expected_total,
                    )
                except (OSError, ValueError, RuntimeError) as exc:
                    self._host.toast_requested.emit(f"分片偏移预检失败：{exc}")
                    if raise_on_error:
                        raise
                    return False
                finally:
                    close_fn = getattr(resp_obj, "close", None)
                    if callable(close_fn):
                        try:
                            close_fn()
                        except (OSError, RuntimeError):
                            _log.debug("关闭 Range 预检响应失败", exc_info=True)
                    if own_sess is not None:
                        try:
                            own_sess.close()
                        except (OSError, RuntimeError):
                            _log.debug("关闭 Range 预检会话失败", exc_info=True)
                if not verdict.ok:
                    self._host.toast_requested.emit(f"分片偏移校验失败：{verdict.reason}")
                    if raise_on_error:
                        raise ValueError(verdict.reason)
                    return False

        rebind_fn = getattr(sched, "rebind_task_source_url", None)
        if not callable(rebind_fn):
            from ...core.task_state import rebind_task_source_url as _fallback_rebind

            def rebind_fn(tid: str, u: str):
                return _fallback_rebind(sched, tid, u)

        try:
            st = rebind_fn(task_id, new_url)
        except (ValueError, KeyError, TypeError, RuntimeError) as exc:
            self._host.toast_requested.emit(f"刷新直链失败：{exc}")
            if raise_on_error:
                raise
            return False

        self._mark_host_tasks_dirty()
        try:
            self._host.tasks_updated.emit()
        except (RuntimeError, TypeError, AttributeError):
            _log.debug("刷新直链后发送任务更新信号失败: %s", task_id, exc_info=True)
        self._host.toast_requested.emit("已更新直链源地址，保留已下载分片继续续传")
        self.refresh()
        if (
            hasattr(self, "split_inspector")
            and _is_qt_valid(self.split_inspector)
            and self.split_inspector.isVisible()
            and self._inspected_task_id == task_id
            and st is not None
        ):
            self.open_inspector(st)
        return True

    def verify_and_resume_expired_part(
        self,
        task_id: str,
        new_url: str,
        *,
        fetcher=None,
        headers: dict[str, str] | None = None,
        allow_overwrite: bool = False,
    ) -> PartResumeOutcome:
        """Execute verified ``Content-Range`` ``.part`` resume for an expired-CDN task without overwriting complete files."""
        from pathlib import Path as _Path

        sched = self._host.sched
        st = sched.tasks.get(task_id) if isinstance(getattr(sched, "tasks", None), dict) else None
        if st is None:
            raise KeyError(f"未找到任务: {task_id}")
        if st.spec.platform == "bt" or str(st.spec.url or "").lstrip().lower().startswith("magnet:"):
            raise ValueError("BT / 磁力任务不支持直链分片续传")
        if st.status == DONE:
            raise ValueError("已完成任务无需刷新直链续传")

        snap = inspect_task_part_resume(st)
        target_path = snap.target_path
        if target_path is None:
            out_dir = str(getattr(st.spec, "out_dir", "") or "").strip() or "."
            fname = snap.filename or "download.bin"
            target_path = _Path(out_dir) / "sites" / "media" / fname

        outcome = resume_part_with_verified_range(
            new_url,
            target_path,
            fetcher=fetcher,
            headers=headers,
            expected_total=snap.expected_total,
            allow_overwrite=allow_overwrite,
        )
        if outcome.ok and outcome.status == "completed":
            st.spec.url = new_url.strip()
            st.folder = str(outcome.target_path.parent)
            st.cur_name = outcome.target_path.name
            st.cur_done = outcome.part_bytes_after
            if outcome.total_bytes:
                st.cur_total = outcome.total_bytes
            st.bytes_done = max(int(st.bytes_done or 0), outcome.part_bytes_after)
            st.status = DONE
            st.ok = max(1, int(st.ok or 0))
            st.fail = 0
            st.ended = time.time()
            st.message = "已验证 Content-Range 偏移并完成分片续传"
            hist = getattr(st, "result_history", None)
            if hist is not None and hasattr(hist, "append_event"):
                st.result_history = hist.append_event(
                    kind="file",
                    status="ok",
                    path=str(outcome.target_path.resolve()),
                    message="verified-part-resume",
                    attempt=f"resume-{int(st.ended)}",
                    at=st.ended,
                )
            self._mark_host_tasks_dirty()
            self._host.toast_requested.emit("已保留分片并完成续传")
        elif outcome.status == "complete_file_exists":
            self._host.toast_requested.emit(outcome.reason or "目标完整文件已存在，未覆盖")
        else:
            if outcome.part_bytes_after > int(st.cur_done or 0):
                st.cur_done = outcome.part_bytes_after
                st.bytes_done = max(int(st.bytes_done or 0), outcome.part_bytes_after)
            self._host.toast_requested.emit(outcome.reason or "分片续传未完成，已保留 .part")
        self.refresh()
        return outcome

    def _prompt_rebind_source_url(self, st: TaskState | None) -> bool:
        if st is None:
            return False
        new_url, ok = studio_prompt(
            self,
            "刷新直链续传",
            "输入新的 HTTP(S) 公网直链（保留 .part 分片续传）：",
            text="",
        )
        if not ok or not str(new_url or "").strip():
            return False
        return self.rebind_task_source_url(st.id, str(new_url).strip())

    @staticmethod
    def _alt_search_keyword(st: TaskState) -> str:
        raw = str(st.cur_name or "").strip()
        if not raw or raw.startswith(("http://", "https://")):
            return ""
        base = os.path.splitext(os.path.basename(raw))[0].strip()
        return base[:60] if len(base) >= 2 else ""

    def _handoff_thunder(self, url: str, *, copy_only: bool = False) -> None:
        from ...core.resource_handoff import encode_thunder_uri, open_in_thunder

        try:
            uri = encode_thunder_uri(url)
        except ValueError as exc:
            self._host.toast_requested.emit(str(exc))
            return
        if copy_only:
            cb = QGuiApplication.clipboard()
            if cb is not None:
                cb.setText(uri)
            self._host.toast_requested.emit("已复制 thunder:// 迅雷专用链接")
            return
        err = open_in_thunder(url)
        self._host.toast_requested.emit(err or "已交给系统迅雷客户端打开")

    @staticmethod
    def _trash_archive_sources(arch_path, *, allowed_paths=None) -> int:
        from pathlib import Path as _Path
        from ...core.archive_extract import detect_split_archive_group
        from ...core.trash import trash_files

        if allowed_paths is not None:
            paths = []
            seen: set[_Path] = set()
            for ap in allowed_paths:
                if not ap:
                    continue
                fp = _Path(ap)
                if not fp.is_file():
                    continue
                rp = fp.resolve()
                if rp not in seen:
                    seen.add(rp)
                    paths.append(str(rp))
        else:
            p = _Path(arch_path)
            split_grp = detect_split_archive_group(p)
            if split_grp is not None:
                paths = [str(v) for v in split_grp.volumes if v.is_file()]
            else:
                paths = [str(p)] if p.is_file() else []
        if not paths:
            return 0
        res = trash_files(paths)
        return len(res.get("trashed") or ())

    def _extract_zip_task(
        self,
        zip_path,
        task: TaskState | None = None,
        *,
        sync: bool | None = None,
        explicit_password: str = "",
    ) -> None:
        from pathlib import Path as _Path
        from ...core.archive_extract import (
            SplitArchiveIncompleteError,
            collect_candidate_passwords,
            extract_archive_with_passwords,
        )
        from ...core.automation_rules import PasswordVaultStore
        from ...core.settings import app_dir

        zp = _Path(zip_path)
        use_sync = bool(os.environ.get("PYTEST_CURRENT_TEST")) if sync is None else bool(sync)
        trash_after = bool(getattr(self, "trash_after_unpack_cb", None) and self.trash_after_unpack_cb.isChecked())
        task_id = task.id if task is not None else ""
        platform = getattr(getattr(task, "spec", None), "platform", "") if task is not None else ""
        extra_pwds: list[str] = []
        if explicit_password:
            extra_pwds.append(explicit_password)
        if task is not None:
            meta = getattr(task.spec.options, "media", None) or {}
            if isinstance(meta, dict) and meta.get("unpack_password"):
                extra_pwds.append(str(meta["unpack_password"]))

        def _work(_stop=None):
            vault = PasswordVaultStore(app_dir())
            if explicit_password:
                cand_pwds = [explicit_password]
            else:
                vault_pwds = vault.candidates_for(
                    task_id=task_id,
                    folder=str(zp.parent),
                    platform=platform,
                    title_hint=zp.name,
                    include_fallbacks=True,
                )
                cand_pwds = collect_candidate_passwords(
                    zp.parent,
                    extra_passwords=extra_pwds,
                    vault_passwords=vault_pwds,
                )
            try:
                dest, count, used_pwd = extract_archive_with_passwords(zp, passwords=cand_pwds)
                remember_pwd = used_pwd or explicit_password
                if remember_pwd:
                    try:
                        vault.remember(
                            remember_pwd,
                            label=zp.name,
                            platform=platform,
                            task_id=task_id,
                            folder=str(zp.parent),
                        )
                    except (OSError, ValueError, TypeError, RuntimeError):
                        _log.debug("写入解压密码库失败: %s", zp.name, exc_info=True)
                trashed = 0
                if trash_after:
                    try:
                        trashed = self._trash_archive_sources(zp)
                    except (OSError, ValueError, TypeError, RuntimeError):
                        _log.debug("解压后移入回收站失败: %s", zp.name, exc_info=True)
                        trashed = 0
                return {
                    "ok": True,
                    "dest": dest,
                    "count": count,
                    "used_pwd": used_pwd,
                    "trashed": trashed,
                    "explicit": bool(explicit_password),
                }
            except SplitArchiveIncompleteError as exc:
                return {"ok": False, "kind": "split", "error": str(exc)}
            except ValueError as exc:
                kind = "password" if ("密码" in str(exc) and not explicit_password) else "error"
                return {"ok": False, "kind": kind, "error": str(exc)}
            except Exception as exc:
                return {"ok": False, "kind": "error", "error": str(exc)}

        if use_sync:
            res = _work()
            self._on_manual_unpack_done(None, zp, task, True, res, None)
            return

        from ..qthreads import FnWorker

        self._host.toast_requested.emit(f"正在后台安全解压：{zp.name}…")
        w = FnWorker(_work)
        self._unpack_workers.add(w)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda r, e, wk=w, p=zp, tk=task: self._on_manual_unpack_done(wk, p, tk, False, r, e),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_manual_unpack_done(self, worker, zip_path, task, use_sync: bool, res, err) -> None:
        if worker is not None:
            self._unpack_workers.discard(worker)
            try:
                from ..qthreads import release

                release(worker)
            except (ImportError, RuntimeError, TypeError, AttributeError):
                _log.debug("释放手动解压工作线程失败", exc_info=True)
        if self._shut:
            return
        if err or not isinstance(res, dict):
            self._host.toast_requested.emit(f"解压失败：{err or '未知错误'}")
            return
        if res.get("ok"):
            dest = res["dest"]
            count = int(res.get("count") or 0)
            used_pwd = str(res.get("used_pwd") or "")
            trashed = int(res.get("trashed") or 0)
            trash_note = f" · 原包已移入回收站({trashed})" if trashed > 0 else ""
            if res.get("explicit"):
                msg = f"已安全解压 {count} 个文件并记忆密码到密码库：{dest.name}{trash_note}"
            else:
                pwd_note = "（已自动匹配解压密码）" if used_pwd else ""
                msg = f"已安全解压 {count} 个文件到：{dest.name}{pwd_note}{trash_note}"
            self._host.toast_requested.emit(msg)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(dest)))
            return
        if res.get("kind") == "split":
            self._host.toast_requested.emit(str(res.get("error") or "分卷压缩包不完整"))
            return
        if res.get("kind") == "password":
            pwd, ok = studio_prompt(
                self,
                "输入解压密码",
                f"压缩包 {zip_path.name} 受密码保护，请输入解压密码：",
                password_mode=True,
            )
            if ok and pwd.strip():
                self._extract_zip_task(zip_path, task=task, sync=use_sync, explicit_password=pwd.strip())
                return
        self._host.toast_requested.emit(f"解压失败：{res.get('error') or '未知错误'}")

    @staticmethod
    def _locate_done_file(st: TaskState):
        from pathlib import Path as _Path

        folder = str(st.folder or "").strip()
        if not folder:
            return None
        p = _Path(folder)
        if p.is_file():
            return p
        if not p.is_dir():
            return None
        if st.cur_name:
            cand = p / os.path.basename(st.cur_name)
            if cand.is_file():
                return cand
        files = sorted((f for f in p.iterdir() if f.is_file()), key=lambda x: x.stat().st_size, reverse=True)
        return files[0] if files else None

    def _cancel_rename_plan_worker(self) -> None:
        self._rename_plan_gen += 1
        rw = getattr(self, "_rename_plan_worker", None)
        if rw is not None:
            self._rename_plan_worker = None
            try:
                from ..qthreads import disconnect_all, release

                rw.cancel()
                disconnect_all(rw.done)
                release(rw)
            except (ImportError, RuntimeError, TypeError, AttributeError):
                _log.debug("取消剧集重命名扫描线程失败", exc_info=True)

    def _probe_inspector_episode_renames(self, folder: str, ren_btn: QPushButton) -> None:
        if self._shut:
            return
        self._cancel_rename_plan_worker()
        from ..qthreads import FnWorker

        self._rename_plan_gen += 1
        gen = self._rename_plan_gen

        def _work(stop, _fd=str(folder)):
            if stop():
                return []
            from ...core.post_process import plan_episode_renames

            return plan_episode_renames(_fd)

        wk = FnWorker(_work, abandon=True)
        self._rename_plan_worker = wk
        QObject.connect(
            wk,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, w=wk, btn=ren_btn: self._on_inspector_episode_plan_done(g, w, btn, res, err),
            Qt.QueuedConnection,
        )
        wk.start()

    def _on_inspector_episode_plan_done(self, gen: int, wk, ren_btn: QPushButton, res, err) -> None:
        if self._rename_plan_worker is wk:
            self._rename_plan_worker = None
        try:
            from ..qthreads import release

            release(wk)
        except (ImportError, RuntimeError, TypeError, AttributeError):
            _log.debug("释放剧集重命名探测线程失败", exc_info=True)
        if self._shut or gen != self._rename_plan_gen or err:
            return
        if isinstance(res, list) and len(res) >= 2 and _is_qt_valid(ren_btn):
            ren_btn.show()

    def _start_inspector_worker(self, fn, on_done, *, busy_toast: str = ""):
        if self._shut:
            return None
        from ..qthreads import FnWorker

        if busy_toast:
            self._host.toast_requested.emit(busy_toast)
        wk = FnWorker(fn, abandon=True)
        self._inspector_workers.add(wk)
        QObject.connect(
            wk,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, w=wk: self._finish_inspector_worker(w, on_done, res, err),
            Qt.QueuedConnection,
        )
        wk.start()
        return wk

    def _finish_inspector_worker(self, worker, on_done, res, err) -> None:
        self._inspector_workers.discard(worker)
        try:
            from ..qthreads import release

            release(worker)
        except (ImportError, RuntimeError, TypeError, AttributeError):
            _log.debug("释放任务详情后台工作线程失败", exc_info=True)
        if self._shut or not _is_qt_valid(self):
            return
        on_done(res, err)

    def _compute_sha256_file(self, file_path) -> None:
        fp = Path(file_path)

        def _work(stop, _p=fp):
            if stop():
                return ""
            from ...core.post_process import compute_file_sha256

            return compute_file_sha256(_p)

        def _done(digest, err) -> None:
            if err:
                self._host.toast_requested.emit(f"计算 SHA-256 失败：{err}")
                return
            if not digest:
                return
            cb = QGuiApplication.clipboard()
            if cb is not None:
                cb.setText(str(digest))
            self._host.toast_requested.emit(f"SHA-256 已复制：{digest[:16]}…{digest[-8:]}")

        self._start_inspector_worker(_work, _done, busy_toast=f"正在后台计算 SHA-256：{fp.name}…")

    def _ffmpeg_remux(self, file_path) -> None:
        fp = Path(file_path)
        ff_bin = getattr(self._host.s, "ffmpeg_path", None) or None

        def _work(stop, _p=fp, _ff=ff_bin):
            if stop():
                return None
            from ...core.post_process import remux_to_mp4

            return remux_to_mp4(_p, ffmpeg_bin=_ff)

        def _done(dst, err) -> None:
            if err:
                self._host.toast_requested.emit(f"封装失败：{err}")
                return
            if dst is None:
                return
            self._host.toast_requested.emit(f"已完成无损 MP4 封装：{dst.name}")
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(dst.parent)))

        self._start_inspector_worker(_work, _done, busy_toast=f"正在后台无损封装 MP4：{fp.name}…")

    def _ffmpeg_extract_audio(self, file_path) -> None:
        fp = Path(file_path)
        ff_bin = getattr(self._host.s, "ffmpeg_path", None) or None

        def _work(stop, _p=fp, _ff=ff_bin):
            if stop():
                return None
            from ...core.post_process import extract_audio_track

            return extract_audio_track(_p, fmt="mp3", ffmpeg_bin=_ff)

        def _done(dst, err) -> None:
            if err:
                self._host.toast_requested.emit(f"提取音轨失败：{err}")
                return
            if dst is None:
                return
            self._host.toast_requested.emit(f"已提取音轨：{dst.name}")
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(dst.parent)))

        self._start_inspector_worker(_work, _done, busy_toast=f"正在后台提取音轨：{fp.name}…")

    def _ffmpeg_tag_audio(self, file_path, task: TaskState | None = None) -> None:
        fp = Path(file_path)
        default_title = fp.stem
        title, ok = studio_prompt(self, "写入音频元信息", "输入标题（留空沿用文件名）：", text=default_title)
        if not ok:
            return
        artist, _ = studio_prompt(
            self,
            "写入音频元信息",
            "输入歌手 / 创作者（选填）：",
            text=platform_text(task) if task is not None else "",
        )
        clean_title = title.strip() or default_title
        clean_artist = artist.strip()
        ff_bin = getattr(self._host.s, "ffmpeg_path", None) or None

        def _work(stop, _p=fp, _t=clean_title, _a=clean_artist, _ff=ff_bin):
            if stop():
                return None
            from ...core.post_process import embed_audio_metadata

            return embed_audio_metadata(_p, title=_t, artist=_a, ffmpeg_bin=_ff)

        def _done(_res, err) -> None:
            if err:
                self._host.toast_requested.emit(f"写入元信息失败：{err}")
                return
            self._host.toast_requested.emit(f"已写入元信息标签：{fp.name}")

        self._start_inspector_worker(_work, _done, busy_toast=f"正在后台写入元信息标签：{fp.name}…")

    def _preview_episode_rename(self, folder: str) -> None:
        def _work(stop, _fd=str(folder)):
            if stop():
                return []
            from ...core.post_process import plan_episode_renames

            return plan_episode_renames(_fd)

        def _done(plan, err) -> None:
            if err:
                self._host.toast_requested.emit(f"扫描剧集重命名方案失败：{err}")
                return
            if not plan:
                self._host.toast_requested.emit("当前目录未识别到可规范化的多集视频文件")
                return
            from ...core.post_process import apply_episode_renames, undo_episode_renames

            preview_lines = [f"{src.name}  →  {dst.name}" for src, dst in plan[:12]]
            if len(plan) > 12:
                preview_lines.append(f"… 共 {len(plan)} 个文件")
            if not studio_confirm(
                self,
                "剧集批量规范重命名预览",
                "确认按以下规则重命名？\n\n" + "\n".join(preview_lines),
                ok_text="确认重命名",
                cancel_text="取消",
                default_ok=False,
            ):
                return
            done = apply_episode_renames(plan)
            self._last_rename_undo = done
            self._host.toast_requested.emit(f"已规范重命名 {len(done)} 集（如误改可在弹窗撤回）")
            if done:
                keep = studio_confirm(
                    self,
                    "重命名完成",
                    f"已完成 {len(done)} 个视频文件规范重命名。\n若不满意可点击「立即撤回」恢复原文件名。",
                    ok_text="保留命名",
                    cancel_text="立即撤回",
                    default_ok=True,
                )
                if not keep:
                    n = undo_episode_renames(done)
                    self._host.toast_requested.emit(f"已撤销 {n} 个文件重命名")

        self._start_inspector_worker(_work, _done, busy_toast="正在后台扫描剧集重命名方案…")

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._refresh_dirty:
            self.refresh()
        elif self._paused_dirty:
            self._paused_dirty = False
            self._refresh_paused_banner()
        if self._bulk_dirty and self.stack.currentIndex() == 1:
            self._bulk_dirty = False
            self.refresh_bulk()
        self._sample_speed()
        self.list_view.viewport().update()

    def hideEvent(self, event) -> None:  # noqa: N802
        if hasattr(self, "_progress_refresh_timer") and self._progress_refresh_timer.isActive():
            self._progress_refresh_timer.stop()
            self._refresh_dirty = True
        if hasattr(self, "_shimmer_clock") and self._shimmer_clock is not None:
            self._shimmer_clock.set_active(False)
        self._shimmer_last_ts = None
        if hasattr(self, "_shimmer_timer") and self._shimmer_timer.isActive():
            self._shimmer_timer.stop()
        if hasattr(self, "_spark_timer") and self._spark_timer.isActive():
            self._spark_timer.stop()
        super().hideEvent(event)

    def _running_visible_region(self) -> QRegion:
        vp = self.list_view.viewport()
        vp_rect = vp.rect()
        if vp_rect.isEmpty() or self.model.rowCount() <= 0:
            return QRegion()
        region = QRegion()
        top_idx = self.list_view.indexAt(QPoint(12, 8))
        start_row = top_idx.row() if top_idx.isValid() else 0
        for row in range(max(0, start_row), self.model.rowCount()):
            idx = self.model.index(row, 0)
            vr = self.list_view.visualRect(idx)
            if vr.top() > vp_rect.bottom():
                break
            if vr.intersects(vp_rect):
                st = self.model.task_at(row)
                if st is not None and st.status == RUNNING:
                    region = region.united(vr.intersected(vp_rect))
        return region

    def _on_shimmer_frame(self, now: float) -> None:
        if not self.isVisible() or not motion_enabled(self) or self.stack.currentIndex() != 0:
            if hasattr(self, "_shimmer_clock") and self._shimmer_clock is not None:
                self._shimmer_clock.set_active(False)
            self._shimmer_last_ts = None
            return
        dt = (1.0 / 60.0) if self._shimmer_last_ts is None else max(1.0 / 240.0, min(0.05, now - self._shimmer_last_ts))
        self._shimmer_last_ts = now
        nxt = self.delegate._shimmer_phase + dt * 0.72
        self.delegate.set_shimmer_phase(nxt)
        self.sparkline.set_pulse_phase(nxt * 0.8)
        if self.sparkline._samples and self.sparkline._samples[-1] > 0:
            self.sparkline.update()
        dirty = self._running_visible_region()
        if not dirty.isEmpty():
            self.list_view.viewport().update(dirty)

    def _tick_shimmer(self) -> None:
        import time
        if not self.isVisible() or not motion_enabled(self):
            self._shimmer_timer.stop()
            return
        self._on_shimmer_frame(time.perf_counter())

    def shutdown(self) -> None:
        self._shut = True
        unbind = getattr(self, "_unbind_theme", None)
        if callable(unbind):
            try:
                unbind()
            except (RuntimeError, TypeError, AttributeError):
                _log.debug("解除传输页主题监听失败", exc_info=True)
        self._arch_load_gen += 1
        aw = getattr(self, "_arch_worker", None)
        if aw is not None:
            self._arch_worker = None
            try:
                from ..qthreads import release

                aw.cancel()
                release(aw)
            except (ImportError, RuntimeError, TypeError, AttributeError):
                _log.debug("关闭归档加载工作线程失败", exc_info=True)
        self._cancel_rename_plan_worker()
        for uw in list(getattr(self, "_unpack_workers", ())):
            self._unpack_workers.discard(uw)
            try:
                from ..qthreads import release

                uw.cancel()
                release(uw)
            except (ImportError, RuntimeError, TypeError, AttributeError):
                _log.debug("关闭解压工作线程失败", exc_info=True)
        for iw in list(getattr(self, "_inspector_workers", ())):
            self._inspector_workers.discard(iw)
            try:
                from ..qthreads import disconnect_all, release

                iw.cancel()
                disconnect_all(iw.done)
                release(iw)
            except (ImportError, RuntimeError, TypeError, AttributeError):
                _log.debug("关闭任务详情后台工作线程失败", exc_info=True)
        clk = getattr(self, "_shimmer_clock", None)
        if clk is not None:
            try:
                clk.close()
            except (RuntimeError, TypeError, AttributeError):
                _log.debug("关闭进度动画帧时钟失败", exc_info=True)
            self._shimmer_clock = None
        for attr in ("_spark_timer", "_shimmer_timer", "_progress_refresh_timer", "_search_debounce_timer"):
            tm = getattr(self, attr, None)
            if tm is not None:
                try:
                    tm.stop()
                except (RuntimeError, TypeError, AttributeError):
                    _log.debug("停止传输页定时器失败: %s", attr, exc_info=True)
        for attr in ("_result_probe_ctrl", "_result_reveal_ctrl"):
            ctrl = getattr(self, attr, None)
            if ctrl is not None:
                try:
                    ctrl.close()
                except (RuntimeError, TypeError, AttributeError):
                    _log.debug("关闭结果控制器失败: %s", attr, exc_info=True)
                setattr(self, attr, None)
        for btn_attr, menu_attr in (("policy_btn", "_policy_menu"), ("pause_menu_btn", "_pause_ctrl_menu")):
            btn = getattr(self, btn_attr, None)
            if _is_qt_valid(btn):
                try:
                    btn.setMenu(None)
                except RuntimeError:
                    _log.debug("解绑传输页按钮菜单失败: %s", btn_attr, exc_info=True)
            menu = getattr(self, menu_attr, None)
            if menu is not None:
                setattr(self, menu_attr, None)
                _safe_delete_later(menu)
        if _is_qt_valid(self):
            for popup_cls in (QDialog, QMenu):
                for popup in self.findChildren(popup_cls):
                    if not _is_qt_valid(popup):
                        continue
                    try:
                        popup.close()
                    except RuntimeError:
                        _log.debug("关闭传输页残留弹窗失败", exc_info=True)
                    _safe_delete_later(popup)

    def _toggle_watch_speed_limit(self, checked: bool) -> None:
        s = self._host.s
        if checked:
            prev_global = int(getattr(s, "global_download_kb", 0) or 0)
            prev_task = int(getattr(s, "speed_limit_kb", 0) or 0)
            self._saved_speed_limits = (prev_global, prev_task)
            self._saved_speed_limit_kb = prev_global
            s.global_download_kb = 2048
            s.speed_limit_kb = 2048
            try:
                s.save()
            except (OSError, ValueError, TypeError, RuntimeError):
                _log.debug("保存看剧限速配置失败", exc_info=True)
            self._host.toast_requested.emit("已开启「看剧限速」：全局限速 2 MB/s")
        else:
            if self._saved_speed_limits is not None:
                prev_global, prev_task = self._saved_speed_limits
                self._saved_speed_limits = None
            else:
                prev_global = int(self._saved_speed_limit_kb or 0)
                prev_task = 0
            s.global_download_kb = prev_global
            s.speed_limit_kb = prev_task
            try:
                s.save()
            except (OSError, ValueError, TypeError, RuntimeError):
                _log.debug("恢复原限速配置保存失败", exc_info=True)
            self._host.toast_requested.emit(
                "已恢复原有下载限速设置" if (prev_global or prev_task) else "已恢复全速下载模式"
            )
        try:
            self._host.refresh_queued_specs()
        except (OSError, ValueError, TypeError, RuntimeError, AttributeError):
            _log.debug("刷新排队任务限速配置失败", exc_info=True)

    def _sync_spark_timer(self, running_n: int | None = None) -> None:
        tmr = getattr(self, "_spark_timer", None)
        if tmr is None:
            return
        if self._shut or not self.isVisible():
            if tmr.isActive():
                tmr.stop()
            return
        if running_n is None:
            running_n = sum(1 for t in self._host.sched.tasks.values() if t.status == RUNNING)
        if running_n > 0:
            if not tmr.isActive():
                tmr.start()
        elif tmr.isActive():
            tmr.stop()

    def _sync_shimmer_state(self, running_n: int | None = None) -> None:
        if running_n is None:
            running_n = sum(1 for t in self._host.sched.tasks.values() if t.status == RUNNING)
        if hasattr(self, "_shimmer_clock") and self._shimmer_clock is not None:
            need_shimmer = running_n > 0 and self.isVisible() and motion_enabled(self) and self.stack.currentIndex() == 0
            if not need_shimmer:
                self._shimmer_last_ts = None
            self._shimmer_clock.set_active(need_shimmer)
        if hasattr(self, "_shimmer_timer") and self._shimmer_timer.isActive():
            self._shimmer_timer.stop()

    @staticmethod
    def _task_key(st: TaskState) -> str:
        tid = str(getattr(st, "id", "") or "").strip()
        return tid if tid else f"obj:{id(st)}"

    @staticmethod
    def _task_attempt_signature(st: TaskState) -> tuple:
        hist = getattr(st, "result_history", None)
        recs = getattr(hist, "records", ()) or () if hist is not None else ()
        file_recs = [r for r in recs if r.kind == "file"]
        if file_recs:
            last_att = file_recs[-1].attempt
            ok_paths = tuple(r.path for r in file_recs if r.attempt == last_att and r.status == "ok")
            return ("hist", last_att, ok_paths)
        return (
            "state",
            int(getattr(st, "_attempt_epoch", 0) or 0),
            str(getattr(st, "folder", "") or ""),
            str(getattr(st, "cur_name", "") or ""),
        )

    def _ensure_post_batch_state(self) -> tuple[dict, dict, set]:
        refs = getattr(self, "_batch_active_refs", None)
        if refs is None:
            refs = {}
            self._batch_active_refs = refs
        hist_paths = getattr(self, "_historical_owned_paths", None)
        if hist_paths is None:
            hist_paths = {}
            self._historical_owned_paths = hist_paths
        proc_keys = getattr(self, "_processed_post_keys", None)
        if proc_keys is None:
            proc_keys = set()
            self._processed_post_keys = proc_keys
        return refs, hist_paths, proc_keys

    def _collect_task_owned_artifacts(self, st: TaskState, all_tasks: list[TaskState] | None = None) -> tuple:
        from pathlib import Path as _Path

        _refs, hist_paths, _proc = TransfersPage._ensure_post_batch_state(self)
        if st is None or st.status != DONE or bool(getattr(st, "incomplete", False)):
            return ()
        hist = getattr(st, "result_history", None)
        if hist is not None:
            if bool(getattr(hist, "unavailable", False)):
                return ()
            recs = getattr(hist, "records", ()) or ()
            file_recs = [r for r in recs if r.kind == "file"]
            if file_recs:
                last_att = file_recs[-1].attempt
                owned: list[_Path] = []
                seen: set[_Path] = set()
                for r in file_recs:
                    if r.attempt != last_att or r.status != "ok" or not r.path:
                        continue
                    fp = _Path(r.path)
                    if fp.is_file():
                        rp = fp.resolve()
                        if rp not in seen:
                            seen.add(rp)
                            owned.append(rp)
                return tuple(owned)

        folder = str(getattr(st, "folder", "") or "").strip()
        cur_name = str(getattr(st, "cur_name", "") or "").strip()
        if not folder:
            return ()
        p = _Path(folder)
        cand: _Path | None = None
        if p.is_file():
            cand = p
        elif p.is_dir() and cur_name and not cur_name.startswith(("http://", "https://")):
            c = p / os.path.basename(cur_name)
            if c.is_file():
                cand = c
        if cand is None:
            return ()
        rp = cand.resolve()
        my_id = TransfersPage._task_key(st)
        my_src = (
            str(getattr(getattr(st, "spec", None), "platform", "") or ""),
            str(getattr(getattr(st, "spec", None), "url", "") or ""),
        )
        hist_owner = hist_paths.get(rp)
        if hist_owner is not None and hist_owner[0] != my_id and (hist_owner[1], hist_owner[2]) != my_src:
            return ()
        if all_tasks:
            for other in all_tasks:
                if other is st:
                    continue
                other_src = (
                    str(getattr(getattr(other, "spec", None), "platform", "") or ""),
                    str(getattr(getattr(other, "spec", None), "url", "") or ""),
                )
                if other_src == my_src:
                    continue
                other_hist = getattr(other, "result_history", None)
                for r in (getattr(other_hist, "records", ()) or ()) if other_hist is not None else ():
                    if r.kind == "file" and r.status == "ok" and r.path:
                        ofp = _Path(r.path)
                        if ofp.is_file() and ofp.resolve() == rp:
                            return ()
        return (rp,)

    def _record_historical_done_task(self, st: TaskState) -> None:
        if st is None or st.status != DONE:
            return
        _refs, hist_paths, _proc = TransfersPage._ensure_post_batch_state(self)
        tkey = TransfersPage._task_key(st)
        plat = str(getattr(getattr(st, "spec", None), "platform", "") or "")
        url = str(getattr(getattr(st, "spec", None), "url", "") or "")
        for rp in TransfersPage._collect_task_owned_artifacts(self, st):
            hist_paths.setdefault(rp, (tkey, plat, url))

    def _observe_batch_state(self, tasks: list[TaskState]) -> None:
        refs, _hist_paths, _proc = TransfersPage._ensure_post_batch_state(self)
        done_seen = getattr(self, "_recorded_historical_done", None)
        if done_seen is None:
            done_seen = set()
            self._recorded_historical_done = done_seen
        for t in tasks:
            tkey = TransfersPage._task_key(t)
            st_val = t.status
            if st_val in (RUNNING, QUEUED):
                prev = refs.get(tkey)
                if prev is None or prev[0].state is not t or prev[0].spec is not t.spec:
                    refs[tkey] = (ResultOwnerRef.capture(t), TransfersPage._task_attempt_signature(t))
            elif st_val == DONE and tkey not in refs:
                hist = getattr(t, "result_history", None)
                recs = getattr(hist, "records", ()) or () if hist is not None else ()
                done_sig = (
                    tkey,
                    id(t),
                    id(t.spec),
                    str(getattr(t, "folder", "") or ""),
                    str(getattr(t, "cur_name", "") or ""),
                    len(recs),
                    recs[-1].path if recs else "",
                )
                if done_sig not in done_seen:
                    TransfersPage._record_historical_done_task(self, t)
                    if len(done_seen) >= 4096:
                        done_seen.clear()
                    done_seen.add(done_sig)

    def _evaluate_batch_transition(self, tasks: list[TaskState]) -> list[TaskState]:
        refs, _hist_paths, proc_keys = TransfersPage._ensure_post_batch_state(self)
        TransfersPage._observe_batch_state(self, tasks)
        active_n = sum(1 for t in tasks if t.status in (RUNNING, QUEUED))
        if active_n > 0:
            self._post_action_fired = False
            self._prev_active_count = active_n
            return []
        self._prev_active_count = 0
        if not refs:
            return []

        by_key = {TransfersPage._task_key(t): t for t in tasks}
        any_batch_paused = False
        succeeded: list[TaskState] = []
        for tkey, (ref, _pre_sig) in list(refs.items()):
            cur = by_key.get(tkey)
            if cur is None:
                continue
            if cur is not ref.state or cur.spec is not ref.spec:
                continue
            if cur.spec.url != ref.url or cur.spec.platform != ref.platform:
                continue
            if cur.status == PAUSED:
                any_batch_paused = True
            elif cur.status == DONE and not bool(getattr(cur, "incomplete", False)):
                done_key = ("batch_done", tkey, TransfersPage._task_attempt_signature(cur))
                if done_key not in proc_keys:
                    succeeded.append(cur)

        if any_batch_paused:
            return []

        refs.clear()
        self._post_action_fired = True
        return succeeded

    def _sample_speed(self) -> None:
        tasks = list(self._host.sched.tasks.values())
        succeeded_batch = TransfersPage._evaluate_batch_transition(self, tasks)
        if succeeded_batch:
            self._run_post_queue_action(succeeded_batch)

        if not self.isVisible():
            self._sync_shimmer_state(0)
            self._sync_spark_timer(0)
            return

        running_n = sum(1 for t in tasks if t.status == RUNNING)
        total_fn = getattr(self._host.sched, "total_speed", None)
        total_bps = float(total_fn()) if callable(total_fn) else sum(
            float(getattr(t, "speed", 0) or 0) for t in tasks if t.status == RUNNING
        )
        self.sparkline.push_speed(total_bps)
        self.speed_lbl.setText(f"{fmt_bytes(total_bps)}/s" if total_bps > 0 else "空闲")

        self._sync_shimmer_state(running_n)
        self._sync_spark_timer(running_n)

    def _run_post_queue_action(self, tasks: list[TaskState], *, sync: bool | None = None) -> None:
        from PySide6.QtWidgets import QApplication

        _refs, _hist_paths, proc_keys = TransfersPage._ensure_post_batch_state(self)
        mode = str(self.post_action_combo.currentData() or "none")
        eligible_tasks: list[TaskState] = []
        for t in tasks:
            if t is None or t.status != DONE or bool(getattr(t, "incomplete", False)):
                continue
            done_key = ("batch_done", TransfersPage._task_key(t), TransfersPage._task_attempt_signature(t))
            if done_key in proc_keys:
                continue
            eligible_tasks.append(t)
        if not eligible_tasks:
            return
        if mode == "none":
            return
        if mode == "notify":
            for t in eligible_tasks:
                proc_keys.add(("batch_done", TransfersPage._task_key(t), TransfersPage._task_attempt_signature(t)))
            QApplication.beep()
            self._host.toast_requested.emit("全部下载已完成")
            return
        if mode == "extract_zip":
            from pathlib import Path as _Path
            from ...core.archive_extract import (
                SplitArchiveIncompleteError,
                collect_candidate_passwords,
                default_extract_dir,
                extract_archive_with_passwords,
                resolve_owned_archive_targets,
            )
            from ...core.automation_rules import PasswordVaultStore
            from ...core.settings import app_dir

            use_sync = bool(os.environ.get("PYTEST_CURRENT_TEST")) if sync is None else bool(sync)
            trash_after = bool(getattr(self, "trash_after_unpack_cb", None) and self.trash_after_unpack_cb.isChecked())
            all_sched_tasks = list(self._host.sched.tasks.values())
            task_owned_map: list[tuple[TaskState, tuple]] = []
            batch_pool: list = []
            for t in eligible_tasks:
                owned = TransfersPage._collect_task_owned_artifacts(self, t, all_sched_tasks)
                proc_keys.add(("batch_done", TransfersPage._task_key(t), TransfersPage._task_attempt_signature(t)))
                if owned:
                    task_owned_map.append((t, owned))
                    batch_pool.extend(owned)

            jobs: list[tuple[str, str, _Path, tuple[_Path, ...], str]] = []
            pre_notes: list[str] = []
            seen_job_entries: set = set()
            for t, owned in task_owned_map:
                targets, notes = resolve_owned_archive_targets(owned, batch_owned_pool=batch_pool)
                for n in notes:
                    if n not in pre_notes:
                        pre_notes.append(n)
                meta = getattr(t.spec.options, "media", None) or {}
                upwd = str(meta.get("unpack_password") or "") if isinstance(meta, dict) else ""
                tid = str(getattr(t, "id", "") or "")
                plat = str(getattr(t.spec, "platform", "") or "")
                for entry_arch, verified_vols in targets:
                    entry_resolved = entry_arch.resolve()
                    art_key = ("artifact_extract", tuple(str(v) for v in verified_vols))
                    if entry_resolved in seen_job_entries or art_key in proc_keys:
                        continue
                    seen_job_entries.add(entry_resolved)
                    proc_keys.add(art_key)
                    jobs.append((tid, plat, entry_arch, verified_vols, upwd))

            if not jobs and not pre_notes:
                return

            def _work_batch(stop=None):
                vault = PasswordVaultStore(app_dir())
                extracted_n = 0
                trashed_n = 0
                incomplete_notes: list[str] = list(pre_notes)
                for tid, plat, arch, verified_vols, upwd in jobs:
                    if stop is not None and (stop() if callable(stop) else stop.is_set()):
                        break
                    if arch is None or not arch.is_file() or default_extract_dir(arch).exists():
                        continue
                    extra_pwds = [upwd] if upwd else []
                    vault_pwds = vault.candidates_for(
                        task_id=tid,
                        folder=str(arch.parent),
                        platform=plat,
                        title_hint=arch.name,
                        include_fallbacks=True,
                    )
                    cand_pwds = collect_candidate_passwords(
                        arch.parent,
                        extra_passwords=extra_pwds,
                        vault_passwords=vault_pwds,
                    )
                    try:
                        _dest, _cnt, used_pwd = extract_archive_with_passwords(arch, passwords=cand_pwds)
                        extracted_n += 1
                        if used_pwd:
                            try:
                                vault.remember(
                                    used_pwd,
                                    label=arch.name,
                                    platform=plat,
                                    task_id=tid,
                                    folder=str(arch.parent),
                                )
                            except (OSError, ValueError, TypeError, RuntimeError):
                                _log.debug("自动解压写入密码库失败: %s", arch.name, exc_info=True)
                        if trash_after:
                            try:
                                trashed_n += self._trash_archive_sources(arch, allowed_paths=verified_vols)
                            except (OSError, ValueError, TypeError, RuntimeError):
                                _log.debug("自动解压移入回收站失败: %s", arch.name, exc_info=True)
                    except SplitArchiveIncompleteError as exc:
                        incomplete_notes.append(f"{arch.name}: {', '.join(exc.missing_volumes)}")
                    except (OSError, ValueError, TypeError, RuntimeError):
                        _log.debug("后台批量解压单个压缩包失败: %s", arch.name, exc_info=True)
                        continue
                return extracted_n, trashed_n, incomplete_notes

            if use_sync:
                res = _work_batch()
                self._on_post_unpack_done(None, res, None)
                return

            from ..qthreads import FnWorker

            self._host.toast_requested.emit("队列已完成，正在后台安全解压下载的压缩包…")
            w = FnWorker(_work_batch)
            self._unpack_workers.add(w)
            QObject.connect(
                w,
                SIGNAL("done(PyObject,PyObject)"),
                self,
                lambda r, e, wk=w: self._on_post_unpack_done(wk, r, e),
                Qt.QueuedConnection,
            )
            w.start()
            return
        if mode == "sleep":
            for t in eligible_tasks:
                proc_keys.add(("batch_done", TransfersPage._task_key(t), TransfersPage._task_attempt_signature(t)))
            if studio_confirm(
                self,
                "下载已完成 · 准备休眠",
                "下载已完成，是否休眠电脑？可选择保持开机。",
                ok_text="立即休眠",
                cancel_text="保持开机",
                danger=True,
                default_ok=False,
            ):
                import subprocess as _sp
                try:
                    _kw = {"creationflags": getattr(_sp, "CREATE_NO_WINDOW", 0x08000000)} if sys.platform == "win32" else {}
                    _sp.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"], **_kw)
                except OSError:
                    pass

    def _on_post_unpack_done(self, worker, res, err) -> None:
        if worker is not None:
            self._unpack_workers.discard(worker)
            try:
                from ..qthreads import release

                release(worker)
            except (ImportError, RuntimeError, TypeError, AttributeError):
                _log.debug("释放后台批量解压线程失败", exc_info=True)
        if self._shut:
            return
        if err or not isinstance(res, tuple) or len(res) != 3:
            self._host.toast_requested.emit(f"后台自动解压失败：{err or '未知错误'}")
            return
        extracted_n, trashed_n, incomplete_notes = res
        msg = f"队列已完成，自动安全解压了 {int(extracted_n)} 个压缩包"
        if trashed_n:
            msg += f"，已移入回收站 {int(trashed_n)} 个原包"
        if incomplete_notes:
            msg += f"（另有分卷缺失：{'; '.join(incomplete_notes[:2])}）"
        self._host.toast_requested.emit(msg)

    def _sync_bulk_selection_ui(self) -> None:
        valid_ids = set(self._bulk_checks.keys())
        self._bulk_selected_ids.intersection_update(valid_ids)
        n = len(self._bulk_selected_ids)
        self.bulk_sel_lbl.setText(f"已选 {n} 个批次")
        self.bulk_sel_all_cb.blockSignals(True)
        self.bulk_sel_all_cb.setChecked(bool(valid_ids) and n == len(valid_ids))
        self.bulk_sel_all_cb.blockSignals(False)

    def _on_bulk_check(self, bid: str, checked: bool) -> None:
        if checked:
            self._bulk_selected_ids.add(bid)
        else:
            self._bulk_selected_ids.discard(bid)
        self._sync_bulk_selection_ui()

    def _toggle_select_all_bulk(self) -> None:
        on = self.bulk_sel_all_cb.isChecked()
        for bid, cb in self._bulk_checks.items():
            cb.blockSignals(True)
            cb.setChecked(on)
            cb.blockSignals(False)
            if on:
                self._bulk_selected_ids.add(bid)
            else:
                self._bulk_selected_ids.discard(bid)
        self._sync_bulk_selection_ui()

    def _cancel_selected_bulk(self) -> None:
        ids = list(self._bulk_selected_ids)
        if not ids:
            self._host.toast_requested.emit("选择要取消的批次")
            return
        n = self._host.cancel_bulk_batches(ids)
        self._host.toast_requested.emit(f"已发起取消 {n} 个批次" if n else "所选批次均已结束")
        self.refresh_bulk()

    def _delete_selected_bulk(self) -> None:
        ids = list(self._bulk_selected_ids)
        if not ids:
            self._host.toast_requested.emit("选择要删除的批次")
            return
        deleted, canceled = self._host.delete_bulk_batches(ids)
        if deleted or canceled:
            msg = f"已删除 {deleted} 个批次" if deleted else ""
            if canceled:
                msg += (f"；已取消 {canceled} 个进行中批次（结算后可再次删除）" if msg else f"已发起取消 {canceled} 个活跃批次，结算后可删除")
            self._host.toast_requested.emit(msg)
        else:
            self._host.toast_requested.emit("未删除任何批次")
        self.refresh_bulk()

    def _clear_finished_bulk(self) -> None:
        ids = [
            str(b.get("id") or "")
            for b in self._host.bulk_batches()
            if int(b.get("claimed", 0) or 0) == 0 and str(b.get("status") or "") not in ("importing", "ready", "paused")
        ]
        if not ids:
            self._host.toast_requested.emit("没有已结束的批量批次可清理")
            return
        deleted, _ = self._host.delete_bulk_batches(ids)
        self._host.toast_requested.emit(f"已清理 {deleted} 个已结束批次")
        self.refresh_bulk()

    def refresh_bulk(self) -> None:
        batches = self._host.bulk_batches()
        self._bulk_top_bar.setVisible(bool(batches))
        status_map = {
            "importing": "导入中",
            "ready": "排队运行",
            "paused": "已暂停",
            "complete": "已完成",
            "canceled": "已取消",
            "interrupted": "导入中断",
        }
        has_store = self._host._bulk_store is not None
        if batches:
            new_order: list[str] = []
            new_action_sigs: dict[str, tuple] = {}
            for b in batches:
                bid = str(b.get("id") or "")
                status = str(b.get("status") or "")
                claimed = int(b.get("claimed", 0) or 0)
                has_failed = int(b.get("failed", 0) or 0) > 0
                del_lbl = "删除批次" if (claimed == 0 and status not in ("importing", "ready")) else "取消并删除"
                new_order.append(bid)
                new_action_sigs[bid] = (status, has_failed, del_lbl, has_store)
            if (
                new_order == self._bulk_row_order
                and len(new_order) == len(self._bulk_row_widgets)
                and all(
                    (entry := self._bulk_row_widgets.get(bid)) is not None
                    and _is_qt_valid(entry["card"])
                    and entry["action_sig"] == new_action_sigs[bid]
                    for bid in new_order
                )
            ):
                for b in batches:
                    bid = str(b.get("id") or "")
                    status = str(b.get("status") or "")
                    entry = self._bulk_row_widgets[bid]
                    new_title = f"{b.get('name') or bid} · {status_map.get(status, status)}"
                    if entry["title_lbl"].text() != new_title:
                        entry["title_lbl"].setText(new_title)
                    new_cnt = (
                        f"总计 {b.get('total', 0)} · 待处理 {b.get('pending', 0)} · 进行中 {b.get('claimed', 0)} · "
                        f"完成 {b.get('done', 0)} · 失败 {b.get('failed', 0)}"
                    )
                    if entry["cnt_lbl"].text() != new_cnt:
                        entry["cnt_lbl"].setText(new_cnt)
                    want_checked = bid in self._bulk_selected_ids
                    if entry["cb"].isChecked() != want_checked:
                        entry["cb"].blockSignals(True)
                        entry["cb"].setChecked(want_checked)
                        entry["cb"].blockSignals(False)
                self._bulk_in_place_updates += 1
                self._sync_bulk_selection_ui()
                return

        self._bulk_checks.clear()
        self._bulk_row_order = []
        self._bulk_row_widgets.clear()
        self._bulk_full_rebuilds += 1
        while self.bulk_lay.count():
            it = self.bulk_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        if not batches:
            self._bulk_selected_ids.clear()
            empty = QLabel("暂无批次，可在采集页导入 TXT 或 CSV", self.bulk_host)
            empty.setProperty("role", "muted")
            self.bulk_lay.addWidget(empty)
            empty.show()
            self.bulk_lay.addStretch(1)
            return
        for b in batches:
            bid = str(b.get("id") or "")
            status = str(b.get("status") or "")
            claimed = int(b.get("claimed", 0) or 0)
            has_failed = int(b.get("failed", 0) or 0) > 0
            del_lbl = "删除批次" if (claimed == 0 and status not in ("importing", "ready")) else "取消并删除"
            card = StudioCard(self.bulk_host)
            cl = card.body_layout()
            top = QHBoxLayout()
            cb = QCheckBox(card)
            cb.setChecked(bid in self._bulk_selected_ids)
            cb.toggled.connect(lambda checked, i=bid: self._on_bulk_check(i, checked))
            self._bulk_checks[bid] = cb
            top.addWidget(cb)
            title_lbl = QLabel(f"{b.get('name') or bid} · {status_map.get(status, status)}", card)
            top.addWidget(title_lbl)
            top.addStretch(1)
            if has_store:
                if status == "ready":
                    p_btn = QPushButton("暂停", card)
                    p_btn.clicked.connect(lambda _c=False, i=bid: self._host.pause_bulk_batch(i))
                    top.addWidget(p_btn)
                elif status == "paused":
                    r_btn = QPushButton("继续", card)
                    r_btn.setProperty("tier", "primary")
                    r_btn.clicked.connect(lambda _c=False, i=bid: self._host.resume_bulk_batch(i))
                    top.addWidget(r_btn)
                if has_failed:
                    rt_btn = QPushButton("重试失败", card)
                    rt_btn.clicked.connect(lambda _c=False, i=bid: self._host.retry_bulk_batch(i))
                    top.addWidget(rt_btn)
                if status in ("ready", "paused"):
                    c_btn = QPushButton("取消批次", card)
                    c_btn.clicked.connect(lambda _c=False, i=bid: self._host.cancel_bulk_batch(i))
                    top.addWidget(c_btn)
                del_btn = QPushButton(del_lbl, card)
                del_btn.setProperty("tier", "ghost")
                del_btn.clicked.connect(lambda _c=False, i=bid: self._host.delete_bulk_batch(i))
                top.addWidget(del_btn)
            cl.addLayout(top)
            cnt_lbl = QLabel(
                f"总计 {b.get('total', 0)} · 待处理 {b.get('pending', 0)} · 进行中 {b.get('claimed', 0)} · "
                f"完成 {b.get('done', 0)} · 失败 {b.get('failed', 0)}",
                card,
            )
            cnt_lbl.setProperty("role", "muted")
            cl.addWidget(cnt_lbl)
            self.bulk_lay.addWidget(card)
            card.show()
            self._bulk_row_order.append(bid)
            self._bulk_row_widgets[bid] = {
                "card": card,
                "cb": cb,
                "title_lbl": title_lbl,
                "cnt_lbl": cnt_lbl,
                "action_sig": (status, has_failed, del_lbl, has_store),
            }
        self.bulk_lay.addStretch(1)
        self._sync_bulk_selection_ui()

    def _requeue_archived_url(self, url: str) -> None:
        if not url:
            return
        added, dup, errs = self._host.admit_text(url)
        if added:
            self._host.toast_requested.emit("已将历史任务重新加入下载队列")
            self.switch_sub("queue")
            self.refresh()
        elif dup:
            self._host.toast_requested.emit("该链接已在当前活跃队列中")
        elif errs:
            self._host.toast_requested.emit(errs[0])

    def _sync_archive_selection_ui(self) -> None:
        valid = set(self._arch_checks.keys())
        self._arch_selected_keys.intersection_update(valid)
        n = len(self._arch_selected_keys)
        self.arch_sel_lbl.setText(f"已选 {n} 条")
        self.arch_sel_all_cb.blockSignals(True)
        self.arch_sel_all_cb.setChecked(bool(valid) and n == len(valid))
        self.arch_sel_all_cb.blockSignals(False)

    def _on_arch_check(self, key: str, checked: bool) -> None:
        if checked:
            self._arch_selected_keys.add(key)
        else:
            self._arch_selected_keys.discard(key)
        self._sync_archive_selection_ui()

    def _toggle_select_all_archive(self) -> None:
        on = self.arch_sel_all_cb.isChecked()
        for key, cb in self._arch_checks.items():
            cb.blockSignals(True)
            cb.setChecked(on)
            cb.blockSignals(False)
            if on:
                self._arch_selected_keys.add(key)
            else:
                self._arch_selected_keys.discard(key)
        self._sync_archive_selection_ui()

    def _delete_archive_keys(self, keys: list[str]) -> None:
        if not keys:
            self._host.toast_requested.emit("选择要删除的归档记录")
            return
        n = self._host.delete_archive_records(keys)
        self._arch_selected_keys.difference_update(keys)
        self._host.toast_requested.emit(f"已删除 {n} 条历史归档记录" if n else "未找到可删除的归档记录")
        self.refresh_archive()

    def _delete_selected_archive(self) -> None:
        self._delete_archive_keys(list(self._arch_selected_keys))

    def _clear_all_archive(self) -> None:
        rows = read_archive()
        if not rows:
            return
        if not studio_confirm(
            self,
            "清空历史归档",
            f"确定永久清除全部 {len(rows)} 条历史归档记录？（不会删除已下载的本地文件）",
            ok_text="永久清空",
            cancel_text="取消",
            danger=True,
            default_ok=False,
        ):
            return
        n = self._host.clear_archive_records()
        self._arch_selected_keys.clear()
        self._host.toast_requested.emit(f"已清空 {n} 条历史归档")
        self.refresh_archive()

    def refresh_archive(self, *, sync: bool | None = None) -> None:
        if self._shut:
            return
        use_sync = bool(os.environ.get("PYTEST_CURRENT_TEST")) if sync is None else bool(sync)
        self._arch_load_gen += 1
        gen = self._arch_load_gen
        prev_worker = self._arch_worker
        if prev_worker is not None:
            self._arch_worker = None
            try:
                from ..qthreads import release

                prev_worker.cancel()
                release(prev_worker)
            except (ImportError, RuntimeError, TypeError, AttributeError):
                _log.debug("取消前序归档加载线程失败", exc_info=True)

        reader = read_archive

        def _load_archive_payload(_stop=None):
            rows = list(reader() or ())
            existing_folders: set[str] = set()
            for row in rows[:60]:
                if isinstance(row, dict):
                    folder = str(row.get("folder") or "").strip()
                    if folder and folder not in existing_folders and os.path.exists(folder):
                        existing_folders.add(folder)
            return rows, existing_folders

        if use_sync:
            try:
                rows, existing_folders = _load_archive_payload()
            except Exception:
                rows, existing_folders = [], set()
            self._render_archive_rows(rows, existing_folders)
            return

        from ..qthreads import FnWorker

        w = FnWorker(_load_archive_payload)
        self._arch_worker = w
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, g=gen, wk=w: self._on_archive_loaded(g, wk, res, err),
            Qt.QueuedConnection,
        )
        w.start()

    def _on_archive_loaded(self, gen: int, worker, res, err) -> None:
        from ..qthreads import release

        if worker is self._arch_worker:
            self._arch_worker = None
        release(worker)
        if self._shut or gen != self._arch_load_gen:
            return
        if err or not isinstance(res, tuple) or len(res) != 2:
            self._render_archive_rows([], set())
            return
        rows, existing_folders = res
        self._render_archive_rows(list(rows or ()), set(existing_folders or ()))

    def _render_archive_rows(self, rows: list, existing_folders: set[str]) -> None:
        self._arch_top_bar.setVisible(bool(rows))
        if rows:
            from collections import Counter as _Counter

            plat_cnt = _Counter(
                (r.get("spec") or {}).get("platform", "unknown")
                for r in rows
                if isinstance(r, dict)
            )
            free_n = sum(plat_cnt.get(k, 0) for k in ("lanzou", "ctfile", "gofile", "pixeldrain", "mediafire"))
            top_p = plat_cnt.most_common(1)[0] if plat_cnt else None
            top_name = (PF.label(top_p[0]) if PF.is_known(top_p[0]) else top_p[0]) if top_p else "—"
            top_note = f"{top_p[1]} 项归档" if top_p else "暂无记录"

            visible_rows = rows[:60]
            new_order: list[str] = []
            row_specs: list[tuple[str, str, str, str, tuple[str, str]]] = []
            for row in visible_rows:
                spec = row.get("spec") if isinstance(row.get("spec"), dict) else {}
                url = str(spec.get("url", "") or "")
                plat = str(spec.get("platform", "unknown") or "unknown")
                folder = str(row.get("folder") or "").strip()
                rkey = archive_record_key(row)
                has_folder = folder if (folder and folder in existing_folders) else ""
                lbl_txt = f"[{PF.label(plat) if PF.is_known(plat) else plat}] {row.get('cur_name') or url}"
                new_order.append(rkey)
                row_specs.append((rkey, url, has_folder, lbl_txt, (url, has_folder)))

            if (
                new_order == self._arch_row_order
                and self._arch_kpi_cards is not None
                and all(_is_qt_valid(k) for k in self._arch_kpi_cards)
                and len(new_order) == len(self._arch_row_widgets)
                and all(
                    (entry := self._arch_row_widgets.get(rkey)) is not None
                    and _is_qt_valid(entry["card"])
                    and entry["action_sig"] == act_sig
                    for rkey, _url, _hf, _txt, act_sig in row_specs
                )
            ):
                k_total, k_free, k_top = self._arch_kpi_cards
                k_total.set_value(str(len(rows)), "本地已完成/结束记录")
                k_free.set_value(str(free_n), "蓝奏 / 城通 / 海外直连")
                k_top.set_value(top_name, top_note)
                for rkey, _url, _hf, lbl_txt, _act_sig in row_specs:
                    entry = self._arch_row_widgets[rkey]
                    if entry["lbl"].text() != lbl_txt:
                        entry["lbl"].setText(lbl_txt)
                    want_checked = rkey in self._arch_selected_keys
                    if entry["cb"].isChecked() != want_checked:
                        entry["cb"].blockSignals(True)
                        entry["cb"].setChecked(want_checked)
                        entry["cb"].blockSignals(False)
                self._arch_in_place_updates += 1
                self._restyle_kpi_cards()
                self._sync_archive_selection_ui()
                return

        self._arch_checks.clear()
        self._arch_row_order = []
        self._arch_row_widgets.clear()
        self._arch_kpi_cards = None
        self._arch_full_rebuilds += 1
        while self.arch_lay.count():
            it = self.arch_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        if not rows:
            self._arch_selected_keys.clear()
            empty = QLabel("暂无已归档的历史任务", self.arch_host)
            empty.setProperty("role", "muted")
            self.arch_lay.addWidget(empty)
            empty.show()
            self.arch_lay.addStretch(1)
            return
        kpi_wrap = QWidget(self.arch_host)
        kpi_row = QHBoxLayout(kpi_wrap)
        kpi_row.setContentsMargins(0, 0, 0, 2)
        kpi_row.setSpacing(10)
        k_total = KpiMetricCard("累计归档任务", str(len(rows)), "本地已完成/结束记录", role="text", parent=kpi_wrap)
        k_free = KpiMetricCard("免登直下通道", str(free_n), "蓝奏 / 城通 / 海外直连", role="ok", parent=kpi_wrap)
        k_top = KpiMetricCard("归档最多的平台", top_name, top_note, role="accent", parent=kpi_wrap)
        kpi_row.addWidget(k_total, 1)
        kpi_row.addWidget(k_free, 1)
        kpi_row.addWidget(k_top, 1)
        self._arch_kpi_cards = (k_total, k_free, k_top)
        self.arch_lay.addWidget(kpi_wrap)
        kpi_wrap.show()
        for rkey, url, has_folder, lbl_txt, act_sig in row_specs:
            card = StudioCard(self.arch_host, padding=(12, 8, 12, 8), spacing=4)
            hl = QHBoxLayout()
            cb = QCheckBox(card)
            cb.setChecked(rkey in self._arch_selected_keys)
            cb.toggled.connect(lambda checked, k=rkey: self._on_arch_check(k, checked))
            self._arch_checks[rkey] = cb
            hl.addWidget(cb)
            row_lbl = QLabel(lbl_txt, card)
            hl.addWidget(row_lbl, 1)
            if url:
                re_b = QPushButton("重新下载", card)
                re_b.clicked.connect(lambda _c=False, u=url: self._requeue_archived_url(u))
                hl.addWidget(re_b)
            if has_folder:
                open_b = QPushButton("打开目录", card)
                open_b.clicked.connect(lambda _c=False, f=has_folder: QDesktopServices.openUrl(QUrl.fromLocalFile(f)))
                hl.addWidget(open_b)
            del_b = QPushButton("删除", card)
            del_b.setProperty("tier", "ghost")
            del_b.clicked.connect(lambda _c=False, k=rkey: self._delete_archive_keys([k]))
            hl.addWidget(del_b)
            card.body_layout().addLayout(hl)
            self.arch_lay.addWidget(card)
            card.show()
            self._arch_row_order.append(rkey)
            self._arch_row_widgets[rkey] = {
                "card": card,
                "cb": cb,
                "lbl": row_lbl,
                "action_sig": act_sig,
            }
        self.arch_lay.addStretch(1)
        self._restyle_kpi_cards()
        self._sync_archive_selection_ui()
