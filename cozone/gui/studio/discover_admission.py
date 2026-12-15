"""Honest Discover admission receipts and themed per-item result panel."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QLabel, QListWidget, QListWidgetItem, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from ...core import bt_policy
from . import theme as _theme_mod
from .theme import TOKENS, studio_theme
from .widgets import StudioCard, _bind_theme_changed


def _hex_to_rgb(color_hex: str) -> tuple[int, int, int]:
    raw = str(color_hex or "").strip().lstrip("#")
    if len(raw) == 3:
        raw = "".join(ch * 2 for ch in raw)
    if len(raw) != 6:
        return (0, 0, 0)
    try:
        return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))
    except ValueError:
        return (0, 0, 0)


def _color_to_rgb(color: str | QColor) -> tuple[int, int, int]:
    if isinstance(color, QColor):
        return (color.red(), color.green(), color.blue()) if color.isValid() else (0, 0, 0)
    return _hex_to_rgb(str(color or ""))


def _relative_luminance(color: str | QColor) -> float:
    """Compute WCAG 2.1 relative luminance, delegating to theme.relative_luminance when available."""
    fn = getattr(_theme_mod, "relative_luminance", None)
    if callable(fn):
        try:
            return float(fn(color))
        except Exception:
            if isinstance(color, QColor) and color.isValid():
                try:
                    return float(fn(color.name()))
                except Exception:
                    pass
    r, g, b = _color_to_rgb(color)

    def _lin(channel: int) -> float:
        c = channel / 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


_srgb_luminance = _relative_luminance


def wcag_contrast_ratio(fg_hex: str | QColor, bg_hex: str | QColor) -> float:
    """Compute WCAG 2.1 contrast ratio between two hex or QColor values."""
    fn = getattr(_theme_mod, "wcag_contrast_ratio", None)
    if callable(fn):
        try:
            return float(fn(fg_hex, bg_hex))
        except Exception:
            if isinstance(fg_hex, QColor) or isinstance(bg_hex, QColor):
                try:
                    f_arg = fg_hex.name() if isinstance(fg_hex, QColor) and fg_hex.isValid() else fg_hex
                    b_arg = bg_hex.name() if isinstance(bg_hex, QColor) and bg_hex.isValid() else bg_hex
                    return float(fn(f_arg, b_arg))
                except Exception:
                    pass
    l1 = _relative_luminance(fg_hex)
    l2 = _relative_luminance(bg_hex)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


_wcag_contrast = wcag_contrast_ratio


def ensure_wcag_foreground(fg_hex: str, bg_hex: str, *, min_ratio: float = 4.5) -> str:
    """Return fg_hex if it meets min_ratio against bg_hex; otherwise choose highest-contrast fallback."""
    if wcag_contrast_ratio(fg_hex, bg_hex) >= min_ratio:
        return fg_hex
    fn = getattr(_theme_mod, "ensure_wcag_contrast", None)
    if callable(fn):
        try:
            res = fn(fg_hex, bg_hex, min_ratio=min_ratio)
            res_hex = res.name() if isinstance(res, QColor) else str(res)
            if res_hex and wcag_contrast_ratio(res_hex, bg_hex) >= min_ratio:
                return res_hex
        except Exception:
            pass
    candidates = (
        studio_theme.token("text"),
        studio_theme.token("accent_fg"),
        studio_theme.token("bg"),
        studio_theme.token("surface"),
        TOKENS["alabaster"]["text"],
        TOKENS["alabaster"]["surface"],
        TOKENS["obsidian"]["text"],
        TOKENS["obsidian"]["bg"],
    )
    return max(candidates, key=lambda cand: wcag_contrast_ratio(cand, bg_hex))


def _theme_table_bg_hexes() -> tuple[str, ...]:
    return (
        studio_theme.token("surface"),
        studio_theme.token("card"),
        studio_theme.token("card2"),
    )


def _ensure_wcag_fg(fg_hex: str, bg_hexes: tuple[str, ...] | None = None, *, min_ratio: float = 4.6) -> QColor:
    """Calibrate *fg_hex* toward theme primary text only when needed to satisfy WCAG AA >= 4.5:1."""
    fg = QColor(fg_hex)
    raw_bgs = tuple(b for b in (bg_hexes if bg_hexes is not None else _theme_table_bg_hexes()) if b)
    bgs = [QColor(b) for b in raw_bgs]
    if not bgs or all(_wcag_contrast(fg, bg) >= min_ratio for bg in bgs):
        return fg
    anchor_hex = studio_theme.token("text")
    fn = getattr(_theme_mod, "ensure_wcag_contrast", None)
    if callable(fn):
        try:
            res = fn(fg, tuple(bgs), min_ratio=min_ratio, fallback_hex=anchor_hex)
            cand = res if isinstance(res, QColor) else QColor(str(res))
            if cand.isValid() and all(_wcag_contrast(cand, bg) >= min_ratio for bg in bgs):
                return cand
        except Exception:
            pass
    anchor = QColor(anchor_hex)
    lo, hi = 0.0, 1.0
    best = anchor
    for _ in range(12):
        mid = (lo + hi) * 0.5
        cand = QColor(
            int(round(fg.red() + (anchor.red() - fg.red()) * mid)),
            int(round(fg.green() + (anchor.green() - fg.green()) * mid)),
            int(round(fg.blue() + (anchor.blue() - fg.blue()) * mid)),
        )
        if all(_wcag_contrast(cand, bg) >= min_ratio for bg in bgs):
            best = cand
            hi = mid
        else:
            lo = mid
    return best


def is_bt_policy_error_message(message: str) -> bool:
    """Detect whether an admission error represents a bt_policy refusal."""
    txt = str(message or "").strip()
    if not txt:
        return False
    return (
        bt_policy.BT_REMOVED_MESSAGE in txt
        or bt_policy.BT_MISSING_COMPONENT_MESSAGE in txt
        or "内置 BT 未开启" in txt
        or "不含内置 BT 组件" in txt
    )


def is_bt_policy_blocked(url: str = "", errors: Iterable[str] = ()) -> bool:
    """Return True if a magnet link or host error is blocked by bt_policy."""
    raw_u = str(url or "").lstrip().lower()
    if raw_u.startswith("magnet:") and not bt_policy.bt_enabled():
        return True
    return any(is_bt_policy_error_message(str(err)) for err in (errors or ()))


@dataclass(frozen=True)
class AdmissionRow:
    title: str
    status: str
    detail: str = ""
    task_id: str = ""
    action: Callable[[], None] | None = None
    category: str = ""


@dataclass(frozen=True)
class AdmissionReceipt:
    """Aggregated truthful admission summary across host (added, dup, errors) calls."""

    added: int = 0
    duplicates: int = 0
    blocked: int = 0
    errors: tuple[str, ...] = ()
    rows: tuple[AdmissionRow, ...] = ()

    @property
    def failed(self) -> int:
        return len(self.errors)

    @property
    def has_queued(self) -> bool:
        return self.added > 0

    @classmethod
    def from_rows(cls, rows: Iterable[AdmissionRow]) -> AdmissionReceipt:
        items = tuple(rows or ())
        added = 0
        duplicates = 0
        blocked = 0
        errors: list[str] = []
        for row in items:
            cat = row.category
            if not cat:
                if row.status in ("已入队", "需登录"):
                    cat = "added"
                elif row.status == "已在队列":
                    cat = "duplicate"
                elif row.status == "未启用BT" or is_bt_policy_error_message(row.detail):
                    cat = "blocked"
                elif row.status in ("失败", "拒绝"):
                    cat = "error"
                else:
                    cat = "handoff"
            if cat == "added":
                added += 1
            elif cat == "duplicate":
                duplicates += 1
            elif cat == "blocked":
                blocked += 1
                msg = row.detail or bt_policy.BT_REMOVED_MESSAGE
                if msg not in errors:
                    errors.append(msg)
            elif cat == "error":
                msg = row.detail or row.status
                if msg not in errors:
                    errors.append(msg)
        return cls(
            added=added,
            duplicates=duplicates,
            blocked=blocked,
            errors=tuple(errors),
            rows=items,
        )

    def summary_text(self) -> str:
        parts: list[str] = []
        if self.added:
            parts.append(f"已入队 {self.added}")
        if self.duplicates:
            parts.append(f"已在队列 {self.duplicates}")
        if self.blocked:
            parts.append(f"未启用BT {self.blocked}")
        non_bt_errors = [e for e in self.errors if not is_bt_policy_error_message(e)]
        error_rows = sum(1 for r in self.rows if r.category == "error" or (not r.category and r.status == "失败"))
        err_count = max(len(non_bt_errors), error_rows)
        if err_count:
            parts.append(f"失败 {err_count}")
        handoff_counts = Counter(
            r.status
            for r in self.rows
            if r.category == "handoff"
            or (not r.category and r.status not in ("已入队", "需登录", "已在队列", "未启用BT", "失败"))
        )
        for status, count in handoff_counts.items():
            parts.append(f"{status} {count}")
        if parts:
            return "  ·  ".join(parts)
        if self.rows:
            counts = Counter(row.status for row in self.rows)
            return "  ·  ".join(f"{status} {count}" for status, count in counts.items())
        return "无入队记录"


def build_host_admission_receipt(
    title: str,
    raw_result: tuple[int, int, Sequence[str]] | dict,
    *,
    admissions: Sequence[object] = (),
    url: str = "",
    platform_label: str = "网盘",
    needs_login: bool = False,
    has_login: bool = True,
) -> AdmissionReceipt:
    """Translate a host admit_text (added, dup, errors) result into an honest AdmissionReceipt.

    Never reports duplicate or bt_policy-blocked items as queued even if a caller/mock supplies
    an inconsistent added count.
    """
    if isinstance(raw_result, dict):
        raw_added = max(0, int(raw_result.get("added") or 0))
        raw_dup = max(0, int(raw_result.get("duplicates") or raw_result.get("dup") or 0))
        raw_err_seq = raw_result.get("errors") or ()
    else:
        a, d, e = raw_result
        raw_added = max(0, int(a or 0))
        raw_dup = max(0, int(d or 0))
        raw_err_seq = e or ()
    raw_errs = tuple(str(err).strip() for err in raw_err_seq if str(err or "").strip())

    # Policy gate always wins: magnet links / bt_policy refusals are never queued.
    if is_bt_policy_blocked(url, raw_errs):
        bt_reason = next((e for e in raw_errs if is_bt_policy_error_message(e)), bt_policy.BT_REMOVED_MESSAGE)
        row = AdmissionRow(title, "未启用BT", bt_reason, category="blocked")
        return AdmissionReceipt(added=0, duplicates=0, blocked=1, errors=(bt_reason,), rows=(row,))

    adm_list = tuple(admissions or ())
    task_id = str(getattr(adm_list[0], "task_id", "") or "") if adm_list else ""

    # Cross-check TaskAdmission.created observations so duplicates can never slip through as added.
    if adm_list and all(hasattr(a, "created") for a in adm_list):
        created_n = sum(1 for a in adm_list if bool(getattr(a, "created", False)))
        dup_n = sum(1 for a in adm_list if not bool(getattr(a, "created", False)))
        real_added = min(raw_added, created_n)
        real_dup = max(raw_dup, dup_n)
    else:
        real_added = raw_added
        real_dup = raw_dup

    if real_added > 0:
        notes: list[str] = []
        if needs_login and not has_login:
            notes.append(f"任务已入队。请在账号中心登录{platform_label}后继续。")
            status = "需登录"
        else:
            status = "已入队"
        if real_dup:
            notes.append(f"另有 {real_dup} 条已在队列")
        if raw_errs:
            notes.append(f"另有 {len(raw_errs)} 条失败：{raw_errs[0]}")
        row = AdmissionRow(title, status, " ".join(notes), task_id=task_id, category="added")
        return AdmissionReceipt(
            added=real_added,
            duplicates=real_dup,
            blocked=0,
            errors=raw_errs,
            rows=(row,),
        )

    if real_dup > 0:
        row = AdmissionRow(title, "已在队列", "任务已在下载队列中", task_id=task_id, category="duplicate")
        return AdmissionReceipt(
            added=0,
            duplicates=real_dup,
            blocked=0,
            errors=raw_errs,
            rows=(row,),
        )

    if raw_errs:
        detail = "；".join(raw_errs[:2])
        row = AdmissionRow(title, "失败", detail, category="error")
        return AdmissionReceipt(added=0, duplicates=0, blocked=0, errors=raw_errs, rows=(row,))

    detail = "没有可入队的下载任务，请检查分享和下载设置。"
    row = AdmissionRow(title, "失败", detail, category="error")
    return AdmissionReceipt(added=0, duplicates=0, blocked=0, errors=(detail,), rows=(row,))


def aggregate_receipts(receipts: Iterable[AdmissionReceipt]) -> AdmissionReceipt:
    """Merge multiple per-item AdmissionReceipt records into one truthful batch receipt."""
    added = 0
    duplicates = 0
    blocked = 0
    errors: list[str] = []
    rows: list[AdmissionRow] = []
    for rec in receipts or ():
        added += max(0, int(rec.added or 0))
        duplicates += max(0, int(rec.duplicates or 0))
        blocked += max(0, int(rec.blocked or 0))
        for err in rec.errors:
            text = str(err or "").strip()
            if text and text not in errors:
                errors.append(text)
        rows.extend(rec.rows)
    return AdmissionReceipt(
        added=added,
        duplicates=duplicates,
        blocked=blocked,
        errors=tuple(errors),
        rows=tuple(rows),
    )


def aggregate_host_admissions(
    entries: Iterable[tuple[str, tuple[int, int, Sequence[str]] | dict] | tuple[str, tuple[int, int, Sequence[str]] | dict, dict]],
) -> AdmissionReceipt:
    """Aggregate a sequence of host (added, dup, errors) results into one AdmissionReceipt."""
    built: list[AdmissionReceipt] = []
    for entry in entries or ():
        if len(entry) == 3:
            title, raw_result, opts = entry
            built.append(build_host_admission_receipt(title, raw_result, **(opts or {})))
        else:
            title, raw_result = entry
            built.append(build_host_admission_receipt(title, raw_result))
    return aggregate_receipts(built)


def receipt_from_magnet_summary(summary: dict, hits: Sequence[object] = ()) -> AdmissionReceipt:
    """Convert resource_download_controller.admit_hits summary dict into an honest AdmissionReceipt."""
    status = str((summary or {}).get("status") or "")
    reason = str((summary or {}).get("reason") or "").strip()
    hit_list = tuple(hits or ())
    if status == "refused" or not bt_policy.bt_enabled():
        is_bt = not bt_policy.bt_enabled() or is_bt_policy_error_message(reason)
        msg = reason or bt_policy.BT_REMOVED_MESSAGE
        rows = tuple(
            AdmissionRow(
                str(getattr(h, "title", "") or "磁力资源"),
                "未启用BT" if is_bt else "失败",
                msg,
                category="blocked" if is_bt else "error",
            )
            for h in (hit_list or (SimpleTitle("磁力资源"),))
        )
        return AdmissionReceipt(
            added=0,
            duplicates=0,
            blocked=len(rows) if is_bt else 0,
            errors=(msg,),
            rows=rows,
        )

    added = max(0, int((summary or {}).get("added") or 0))
    duplicates = max(0, int((summary or {}).get("already_queued") or 0))
    items = tuple((summary or {}).get("items") or ())
    rows_out: list[AdmissionRow] = []
    errors: list[str] = []
    blocked = 0
    for item in items:
        it_title = str(item.get("title") or "磁力资源")
        it_status = str(item.get("status") or "")
        it_reason = str(item.get("reason") or "").strip()
        it_tid = str(item.get("task_id") or "")
        if it_status in ("added", "requeued"):
            rows_out.append(AdmissionRow(it_title, "已入队", "", task_id=it_tid, category="added"))
        elif it_status in ("already_queued", "merged"):
            rows_out.append(AdmissionRow(it_title, "已在队列", it_reason or "任务已在下载队列中", task_id=it_tid, category="duplicate"))
        elif it_status == "refused" and is_bt_policy_error_message(it_reason):
            blocked += 1
            if it_reason not in errors:
                errors.append(it_reason)
            rows_out.append(AdmissionRow(it_title, "未启用BT", it_reason, category="blocked"))
        else:
            err_msg = it_reason or "未能加入下载"
            if err_msg not in errors:
                errors.append(err_msg)
            rows_out.append(AdmissionRow(it_title, "失败", err_msg, category="error"))
    return AdmissionReceipt(
        added=added,
        duplicates=duplicates,
        blocked=blocked,
        errors=tuple(errors),
        rows=tuple(rows_out),
    )


@dataclass(frozen=True)
class SimpleTitle:
    title: str


class AdmissionResults(QWidget):
    locate_requested = Signal(str)

    def __init__(self, rows: list[AdmissionRow] | tuple[AdmissionRow, ...] | AdmissionReceipt, parent: QWidget | None = None):
        super().__init__(parent)
        if isinstance(rows, AdmissionReceipt):
            self.receipt = rows
            self.rows = rows.rows
        else:
            self.rows = tuple(rows or ())
            self.receipt = AdmissionReceipt.from_rows(self.rows)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self.head_card = StudioCard(self, padding=(12, 10, 12, 10), spacing=4)
        self.summary_label = QLabel(self.receipt.summary_text(), self.head_card)
        self.summary_label.setTextFormat(Qt.PlainText)
        self.summary_label.setWordWrap(True)
        self.summary_label.setProperty("role", "section")
        self.summary_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.head_card.body_layout().addWidget(self.summary_label)
        layout.addWidget(self.head_card)

        self.results = QListWidget(self)
        self.results.setAccessibleName("逐项入队结果")
        self.results.setWordWrap(True)
        self.results.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        for row in self.rows:
            line = f"{row.title} · {row.status}"
            if row.detail:
                line += "\n" + row.detail
            self.results.addItem(QListWidgetItem(line))
        layout.addWidget(self.results, 1)

        self.action_btn = QPushButton(self)
        self.action_btn.setProperty("tier", "primary")
        self.action_btn.setCursor(Qt.PointingHandCursor)
        self.action_btn.setFixedHeight(32)
        layout.addWidget(self.action_btn)

        self.results.currentRowChanged.connect(self._sync_action)
        self.action_btn.clicked.connect(self._activate)
        if self.rows:
            self.results.setCurrentRow(0)
        else:
            self._sync_action(-1)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def theme_contrast_pairs(self) -> dict[str, tuple[str, str]]:
        """Expose active foreground/background hex pairs for WCAG AA (>= 4.5:1) verification."""
        card_bg = studio_theme.token("card")
        input_bg = studio_theme.token("input")
        accent_bg = studio_theme.token("accent")
        return {
            "summary": (ensure_wcag_foreground(studio_theme.token("text"), card_bg), card_bg),
            "list_item": (ensure_wcag_foreground(studio_theme.token("text"), input_bg), input_bg),
            "action_btn": (ensure_wcag_foreground(studio_theme.token("accent_fg"), accent_bg), accent_bg),
        }

    def apply_theme(self, _name: str = "") -> None:
        try:
            pairs = self.theme_contrast_pairs()
            sum_fg, card_bg = pairs["summary"]
            item_fg, list_bg = pairs["list_item"]
            btn_fg, btn_bg = pairs["action_btn"]
            border_col = studio_theme.token("border")
            sel_bg = studio_theme.token("sel")
            sel_fg = ensure_wcag_foreground(studio_theme.token("text"), sel_bg)
            self.summary_label.setStyleSheet(f"color: {sum_fg}; background: transparent;")
            self.results.setStyleSheet(
                f"QListWidget {{ background: {list_bg}; color: {item_fg}; border: 1px solid {border_col}; border-radius: 8px; padding: 4px; }}"
                f"QListWidget::item {{ padding: 6px 8px; color: {item_fg}; }}"
                f"QListWidget::item:selected {{ background: {sel_bg}; color: {sel_fg}; border-radius: 6px; }}"
            )
            self.action_btn.setStyleSheet(
                f"QPushButton {{ background: {btn_bg}; color: {btn_fg}; border: none; border-radius: 7px; padding: 0 14px; font-weight: 600; }}"
            )
            self.head_card.update()
        except RuntimeError:
            pass

    def _sync_action(self, index: int) -> None:
        row = self.rows[index] if 0 <= index < len(self.rows) else None
        self.action_btn.setText("定位任务" if row and row.task_id else "在工坊打开")
        self.action_btn.setVisible(bool(row and (row.task_id or row.action)))

    def _activate(self) -> None:
        index = self.results.currentRow()
        if index < 0 or index >= len(self.rows):
            return
        row = self.rows[index]
        if row.task_id:
            self.locate_requested.emit(row.task_id)
        elif row.action is not None:
            row.action()
