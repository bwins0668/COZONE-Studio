"""Parts of the DB detail panel (v0.90): duck-type/format helpers, RAM-only images, fold sections.

Images never touch the disk: scaled pixmaps live in a memory-only ``_PosterCache``, full-resolution
ones in a small bounded LRU.  Which sections are unfolded is kept per process only (``FOLD_STATE``).
"""
from __future__ import annotations

import re
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from urllib.request import Request, urlopen

from PySide6.QtCore import QDateTime, QObject, QRect, QRectF, QSize, Qt, QTimer, SIGNAL, Signal
import shiboken6
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPalette, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..qthreads import FnWorker, disconnect_all, release
from .cinema_poster_wall import _PosterCache
from .javdb_web_bridge import redact_portal_text
from .motion import CollapsibleSection
from .theme import TOKENS, studio_theme
from .widgets import _bind_theme_changed

MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_ACTIVE = 4                        # concurrent image fetches
MAX_SCALED = 160                      # scaled pixmaps in memory
MAX_FULL = 24                         # full-resolution images in memory ...
MAX_FULL_BYTES = 96 * 1024 * 1024     # ... and their total size
FETCH_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"

FOLD_HEADER_H = 44
FOLD_DEFAULTS = {"meta": False, "magnets": True, "reviews": False, "lists": False, "related": False}
FOLD_STATE: dict[str, bool] = {}      # this process only, never saved
LOCAL_CACHE_BADGE_TEXT = "已本地缓存 · 本地直放"


# ── duck-type and format helpers ────────────────────────────────────────────
def field(src, key: str, default=None):
    """Read ``key`` from a dict or an attr object (the client seam is either shape)."""
    if src is None:
        return default
    if isinstance(src, dict):
        return src.get(key, default)
    return getattr(src, key, default)


_ERR_PREFIX_RE = re.compile(r"^(?:[A-Za-z_][\w.]*(?:Error|Exception|Timeout|Warning)\s*:\s*)+")
_ISO_DATE_RE = re.compile(r"\b(?:19|20)\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\b")
_FORBIDDEN_CODE_TOKEN_RE = re.compile(r"javdb", re.IGNORECASE)
_FC2_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])FC2[-_ ]?(PPV[-_ ]?)?(\d{4,9})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_HYPHEN_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-Za-z0-9]{1,12})([-_])(\d{1,9}[A-Za-z]?)(?![A-Za-z0-9])"
)
_BARE_ALNUM_CODE_RE = re.compile(r"^[A-Za-z]{1,8}\d{2,9}[A-Za-z]?$")


def extract_clean_movie_code(detail=None, item=None, *, fallback_number: str = "") -> str:
    """Extract a clean, uppercase catalog code (e.g. ``DEMO-101``) without title or site noise."""
    explicit_candidates: list[str] = []
    for key in ("code", "number"):
        val = field(detail, key)
        if val:
            explicit_candidates.append(str(val).strip())
    if fallback_number:
        explicit_candidates.append(str(fallback_number).strip())
    for key in ("code", "number"):
        val = field(item, key)
        if val:
            explicit_candidates.append(str(val).strip())

    freeform_candidates: list[str] = []
    for src, key in ((item, "remarks"), (item, "title"), (detail, "title"), (detail, "origin_title")):
        val = field(src, key)
        if val:
            freeform_candidates.append(str(val).strip())

    def _scan_text(raw: str, *, allow_bare: bool) -> str:
        if not raw:
            return ""
        cleaned = _ISO_DATE_RE.sub(" ", raw)
        cleaned = re.sub(r"[\[\]【】()（）]", " ", cleaned).strip()
        if not cleaned or cleaned in ("—", "-", "_"):
            return ""
        m_fc2 = _FC2_CODE_RE.search(cleaned)
        if m_fc2:
            ppv = "-PPV-" if m_fc2.group(1) else "-"
            return f"FC2{ppv}{m_fc2.group(2)}"
        for m in _HYPHEN_CODE_RE.finditer(cleaned):
            prefix, sep, suffix = m.group(1), m.group(2), m.group(3)
            full_tok = f"{prefix}{sep}{suffix}"
            if _FORBIDDEN_CODE_TOKEN_RE.search(full_tok):
                continue
            has_alpha_prefix = any(ch.isalpha() for ch in prefix)
            is_studio_date_code = prefix.isdigit() and len(prefix) == 6 and suffix.isdigit() and 2 <= len(suffix) <= 4
            if has_alpha_prefix:
                return f"{prefix.upper()}-{suffix.upper()}"
            if is_studio_date_code:
                return f"{prefix}{sep}{suffix}"
        if allow_bare:
            for tok in cleaned.split():
                if _FORBIDDEN_CODE_TOKEN_RE.search(tok):
                    continue
                if _BARE_ALNUM_CODE_RE.fullmatch(tok):
                    return tok.upper()
        return ""

    for cand in explicit_candidates:
        found = _scan_text(cand, allow_bare=True)
        if found:
            return found
    for cand in freeform_candidates:
        found = _scan_text(cand, allow_bare=False)
        if found:
            return found
    return ""


def relative_luminance(color: QColor | str) -> float:
    """Compute WCAG 2.1 relative luminance for a QColor or hex color string."""
    c = color if isinstance(color, QColor) else (QColor(str(color)) if color else QColor(0, 0, 0))

    def _ch(v: int) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _ch(c.red()) + 0.7152 * _ch(c.green()) + 0.0722 * _ch(c.blue())


def contrast_ratio(fg: QColor | str, bg: QColor | str) -> float:
    """Compute WCAG 2.1 contrast ratio between two colors."""
    l1, l2 = relative_luminance(fg), relative_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def ensure_wcag_fg(fg_hex: str, bg_hex: str, *, min_ratio: float = 4.5) -> str:
    """Return ``fg_hex`` if it meets ``min_ratio`` against ``bg_hex``, else shift toward high-contrast ink."""
    dark_ink = QColor(TOKENS["alabaster"]["text"])
    light_ink = QColor(TOKENS["alabaster"]["surface"])
    fg = QColor(str(fg_hex)) if fg_hex else QColor(light_ink)
    bg = QColor(str(bg_hex)) if bg_hex else QColor(0, 0, 0)
    if not fg.isValid() or not bg.isValid():
        return fg_hex
    if contrast_ratio(fg, bg) >= min_ratio:
        return fg.name()
    target = light_ink if contrast_ratio(light_ink, bg) >= contrast_ratio(dark_ink, bg) else dark_ink
    for step in range(1, 21):
        t = step / 20.0
        cand = QColor(
            round(fg.red() + (target.red() - fg.red()) * t),
            round(fg.green() + (target.green() - fg.green()) * t),
            round(fg.blue() + (target.blue() - fg.blue()) * t),
        )
        if contrast_ratio(cand, bg) >= min_ratio:
            return cand.name()
    return target.name()


def build_detail_section_qss(section_object_name: str = "") -> str:
    """Build WCAG AA (>= 4.5:1) stylesheet for detail fold sections, tables, badges, and source rows."""
    t = studio_theme.token
    r = studio_theme.metric("card_r")
    scale = max(85, min(150, int(getattr(studio_theme, "scale_pct", 100) or 100))) / 100.0

    def _px(base: int) -> int:
        return max(9, int(round(base * scale)))

    f11, f12, f13 = _px(11), _px(12), _px(13)
    bg = t("bg")
    card2 = t("card2")
    hover = t("hover")
    divider = t("divider")
    border = t("border")
    border_strong = t("border_strong")
    accent = t("accent")
    accent_bg = t("accent_bg")
    ok_bg = t("ok_bg")
    warn_bg = t("warn_bg")

    text_bg = ensure_wcag_fg(t("text"), bg, min_ratio=5.0)
    muted_bg = ensure_wcag_fg(t("muted"), bg, min_ratio=5.0)
    text_card2 = ensure_wcag_fg(t("text"), card2, min_ratio=5.0)
    muted_card2 = ensure_wcag_fg(t("muted"), card2, min_ratio=5.0)
    tag_fg = ensure_wcag_fg(t("text"), accent_bg, min_ratio=5.2)
    sub_fg = ensure_wcag_fg(t("warn"), warn_bg, min_ratio=5.5)
    hd_fg = ensure_wcag_fg(t("ok"), ok_bg, min_ratio=5.5)
    pikpak_fg = ensure_wcag_fg(t("accent_fg"), accent, min_ratio=5.5)
    stars_fg = ensure_wcag_fg(t("accent"), bg, min_ratio=5.0)
    scope = f"QFrame#{section_object_name}" if section_object_name else "QFrame"

    return f"""
        {scope} {{
            background-color: {bg};
            border: none;
            border-top: 1px solid {divider};
        }}
        QWidget#dbDetailFoldBody, QWidget#dbDetailFoldClip, QWidget#dbDetailTagsHost,
        QWidget#dbDetailMagnetBar, QWidget#dbDetailReviewsList,
        QWidget#dbDetailMagnetsList, QWidget#dbDetailListsList, QWidget#dbDetailStripInner {{
            background: transparent;
        }}
        QFrame#dbDetailMetaTable, QFrame#dbDetailActorMovies {{
            background: transparent; border: none;
        }}
        QPushButton#dbDetailFoldHeader {{
            background: transparent; border: 1px solid transparent; border-radius: {r}px; padding: 0px;
        }}
        QPushButton#dbDetailFoldHeader:hover {{ background-color: {hover}; }}
        QPushButton#dbDetailFoldHeader:focus {{ border: 1px solid {border_strong}; }}
        QLabel#dbDetailFoldChevron {{ background: transparent; border: none; }}
        QLabel#dbDetailSectionTitle {{
            color: {text_bg}; font-size: {f13}px; font-weight: bold;
            background: transparent; border: none;
        }}
        QLabel#dbDetailFoldSummary, QLabel#dbDetailKey, QLabel#dbDetailSummary,
        QLabel#dbDetailRelatedMsg, QLabel#dbDetailReviewsMsg,
        QLabel#dbDetailMagnetsMsg, QLabel#dbDetailListsMsg {{
            color: {muted_bg}; font-size: {f12}px; background: transparent; border: none;
        }}
        QLabel#dbDetailValue, QLabel#dbDetailRelease, QLabel#dbDetailDuration,
        QLabel#dbDetailScore, QLabel#dbDetailDirector, QLabel#dbDetailMaker,
        QLabel#dbDetailSeries, QLabel#dbDetailPublisher, QLabel#dbDetailActors,
        QLabel#dbDetailReviewBody {{
            color: {text_bg}; font-size: {f12}px; background: transparent; border: none;
        }}
        QLabel#dbDetailMagnetName, QLabel#dbDetailReviewUser, QLabel#dbDetailListName {{
            color: {text_bg}; font-size: {f12}px; font-weight: bold;
            background: transparent; border: none;
        }}
        QLabel#dbDetailMagnetMeta, QLabel#dbDetailReviewTime,
        QLabel#dbDetailReviewLikes, QLabel#dbDetailListMeta {{
            color: {muted_bg}; font-size: {f11}px; background: transparent; border: none;
        }}
        QLabel#dbDetailReviewStars {{
            color: {stars_fg}; font-size: {f12}px; background: transparent; border: none;
        }}
        QLabel#dbDetailTag {{
            color: {tag_fg}; background-color: {accent_bg};
            border: 1px solid {border}; border-radius: 9px; padding: 2px 9px; font-size: {f11}px;
        }}
        QLabel#dbDetailChip {{
            color: {muted_card2}; background-color: {card2};
            border: 1px solid {border}; border-radius: 8px; padding: 1px 8px; font-size: {f11}px;
        }}
        QLabel#dbDetailChipSub {{
            color: {sub_fg}; background-color: {warn_bg};
            border: none; border-radius: 8px; padding: 1px 8px; font-size: {f11}px;
        }}
        QLabel#dbDetailChipHd {{
            color: {hd_fg}; background-color: {ok_bg};
            border: none; border-radius: 8px; padding: 1px 8px; font-size: {f11}px;
        }}
        QLabel#dbDetailChipPikpak {{
            color: {pikpak_fg}; background-color: {accent};
            border: none; border-radius: 8px; padding: 1px 8px; font-size: {f11}px;
        }}
        QLabel#dbDetailCacheBadge {{
            color: {hd_fg}; background-color: {ok_bg};
            border: 1px solid {border}; border-radius: 9px;
            padding: 2px 10px; font-size: {f11}px; font-weight: 600;
        }}
        QFrame#dbDetailMagnetItem, QFrame#dbDetailReviewItem, QFrame#dbDetailListCard {{
            background-color: transparent;
            border: none; border-bottom: 1px solid {divider}; border-radius: 0px;
        }}
        QFrame#dbDetailRelatedCard, QFrame#dbDetailActorCard {{
            background-color: {card2}; border: 1px solid {border}; border-radius: 8px;
        }}
        QLabel#dbDetailCardNumber {{
            color: {muted_card2}; font-size: {f11}px; background: transparent; border: none;
        }}
        QLabel#dbDetailCardTitle {{
            color: {text_card2}; font-size: {f11}px; background: transparent; border: none;
        }}
        QPushButton#dbDetailMagnetSortBtn, QPushButton#dbDetailSectionRetryBtn,
        QPushButton#dbDetailSendBtn, QPushButton#dbDetailMoreBtn,
        QPushButton#dbDetailMagnetsMoreBtn, QPushButton#dbDetailCopyBtn {{
            color: {text_card2}; background-color: {card2};
            border: 1px solid {border}; border-radius: 8px;
            padding: 4px 10px; font-size: {f12}px;
        }}
        QPushButton#dbDetailMagnetSortBtn:hover, QPushButton#dbDetailSectionRetryBtn:hover,
        QPushButton#dbDetailSendBtn:hover, QPushButton#dbDetailMoreBtn:hover,
        QPushButton#dbDetailMagnetsMoreBtn:hover, QPushButton#dbDetailCopyBtn:hover {{
            background-color: {hover}; border: 1px solid {border_strong};
        }}
        QPushButton#dbDetailCopyBtn[copied="true"] {{
            color: {hd_fg}; background-color: {ok_bg}; border: 1px solid {border_strong};
        }}
    """


def err_text(err) -> str:
    """FnWorker flattens exceptions to ``Type: message``; users only get the redacted message."""
    text = str(err or "").strip()
    stripped = _ERR_PREFIX_RE.sub("", text)
    return redact_portal_text(stripped).strip() or "未知错误"


def err_kind(err) -> str:
    """'unauth' | 'error' from the error's state/code/kind or the markers in its text."""
    for attr in ("state", "code", "kind"):
        v = getattr(err, attr, None)
        if isinstance(v, str) and v.upper() in ("UNAUTHENTICATED", "SESSION_EXPIRED"):
            return "unauth"
    text = str(err)
    markers = ("UNAUTHENTICATED", "SESSION_EXPIRED", "JWTVerificationError", "登录", "未登录")
    return "unauth" if any(m in text for m in markers) else "error"


def normalize_detail(d):
    """Any mapping payload (``{movie: {...}}`` or flat) → the flat detail; attr objects as they are."""
    if not isinstance(d, Mapping):
        return d
    from ...core import javdb_api

    fn = getattr(javdb_api, "normalize_movie_detail", None)
    return fn(d) if callable(fn) else d


def as_int(v, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def as_float(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def names(items) -> list[str]:
    """tags/actors/… given as plain strings or {name}/obj shapes."""
    out: list[str] = []
    for it in items or []:
        if isinstance(it, str):
            if it.strip():
                out.append(it.strip())
        else:
            n = field(it, "name") or field(it, "tag") or field(it, "title")
            if n:
                out.append(str(n))
    return out


def img_url(item) -> str:
    """A preview/related image: a plain url string or an object with an url field."""
    if isinstance(item, str):
        return item.strip()
    for key in ("thumb_url", "url", "cover_url", "poster_url", "large_url", "preview_url"):
        u = field(item, key)
        if u:
            return str(u).strip()
    return ""


def img_large(item) -> str:
    if not isinstance(item, str):
        u = field(item, "large_url")
        if u:
            return str(u).strip()
    return img_url(item)


def fmt_time(v) -> str:
    """created_at: unix seconds or an ISO-ish string → 'YYYY-MM-DD' / short."""
    if isinstance(v, bool) or v is None:
        return ""
    if isinstance(v, (int, float)):
        return QDateTime.fromSecsSinceEpoch(int(v)).toString("yyyy-MM-dd")
    s = str(v).strip()
    if not s:
        return ""
    if s.isdigit():
        return QDateTime.fromSecsSinceEpoch(int(s)).toString("yyyy-MM-dd")
    return s.replace("T", " ")[:16]


def fmt_size(mib) -> str:
    n = as_float(mib, 0.0)
    if n <= 0:
        return ""
    return f"{n / 1024:.2f} GB" if n >= 1024 else f"{int(n)} MB"


def fmt_stars(score) -> str:
    n = as_int(score, 0)
    if n <= 0:
        return ""
    n = min(5, n)
    return "★" * n + "☆" * (5 - n)


def fmt_score(score) -> str:
    if isinstance(score, (int, float)) and not isinstance(score, bool) and score > 0:
        return f"{score:.1f}"
    return score.strip() if isinstance(score, str) else ""


# ── small widgets ───────────────────────────────────────────────────────────
def plain(text: str, name: str, *, wrap: bool = False) -> QLabel:
    """Server text: never rich text, and long unbroken words must not widen the panel."""
    lbl = QLabel(text)
    lbl.setTextFormat(Qt.PlainText)
    lbl.setObjectName(name)
    if wrap:
        lbl.setWordWrap(True)
        sp = lbl.sizePolicy()
        sp.setHorizontalPolicy(QSizePolicy.Ignored)
        lbl.setSizePolicy(sp)
    return lbl


_MUTED_ELIDED_NAMES = frozenset({
    "dbDetailFoldSummary",
    "dbDetailNumber",
    "dbDetailCardNumber",
    "dbDetailMagnetMeta",
})


class ElidedLabel(QLabel):
    """One line that gives way to its neighbours and ends in … when it does not fit."""

    clicked = Signal()

    def __init__(self, text: str, name: str) -> None:
        super().__init__(text)
        self._clickable = False
        self.setTextFormat(Qt.PlainText)
        self.setObjectName(name)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def set_clickable(self, enabled: bool) -> None:
        self._clickable = bool(enabled)
        self.setCursor(Qt.PointingHandCursor if self._clickable else Qt.ArrowCursor)

    def mousePressEvent(self, e) -> None:  # noqa: N802 - Qt override
        if self._clickable and e.button() == Qt.LeftButton:
            e.accept()
            self.clicked.emit()
            return
        super().mousePressEvent(e)

    def apply_theme(self) -> None:
        """Sync foreground palette color with WCAG >= 4.5:1 across all 4 studio themes."""
        name = self.objectName()
        bg_role = "card2" if name == "dbDetailCardNumber" else "bg"
        fg_role = "muted" if name in _MUTED_ELIDED_NAMES else "text"
        fg_hex = ensure_wcag_fg(studio_theme.token(fg_role), studio_theme.token(bg_role))
        pal = self.palette()
        col = QColor(fg_hex)
        pal.setColor(QPalette.WindowText, col)
        pal.setColor(QPalette.Text, col)
        self.setPalette(pal)
        self.update()

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(0, super().minimumSizeHint().height())

    def paintEvent(self, _e) -> None:  # noqa: N802 - Qt override
        p = QPainter(self)
        r = self.contentsRect()
        p.setPen(self.palette().color(self.foregroundRole()))
        p.drawText(r, int(Qt.AlignLeft | Qt.AlignVCenter),
                   self.fontMetrics().elidedText(self.text(), Qt.ElideRight, r.width()))
        p.end()


class ClickableFrame(QFrame):
    """A card that is a button as a whole (its labels let the press through)."""

    clicked = Signal()

    def mousePressEvent(self, e) -> None:  # noqa: N802 - Qt override
        if e.button() == Qt.LeftButton:
            e.accept()
            self.clicked.emit()
            return
        super().mousePressEvent(e)


class ClickableLabel(QLabel):
    clicked = Signal()

    def mousePressEvent(self, e) -> None:  # noqa: N802 - Qt override
        if e.button() == Qt.LeftButton:
            e.accept()
            self.clicked.emit()
            return
        super().mousePressEvent(e)


class CoverLabel(ClickableLabel):
    """The cover: follows the panel's width, keeps the picture's aspect ratio."""

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumSize(1, 1)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def apply_theme(self) -> None:
        """Trigger immediate repaint against the active theme card surface."""
        self.update()

    def resizeEvent(self, e) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(e)
        h = max(120, min(340, round(self.width() * 0.62)))
        if self.height() != h:
            self.setFixedHeight(h)

    def paintEvent(self, _e) -> None:  # noqa: N802 - Qt override
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform, True)
        rect = QRectF(self.rect())
        clip = QPainterPath()
        clip.addRoundedRect(rect, 8.0, 8.0)
        p.setClipPath(clip)
        p.fillRect(rect, studio_theme.color("card2"))
        pm = self.pixmap()
        if pm is not None and not pm.isNull():
            size = pm.size().scaled(self.size(), Qt.KeepAspectRatio)
            p.drawPixmap(QRect((self.width() - size.width()) // 2, (self.height() - size.height()) // 2,
                               size.width(), size.height()), pm)
        p.end()


class _FoldHeader(QPushButton):
    """The clickable, keyboard-focusable line of a fold section (Space / Enter toggle)."""

    def keyPressEvent(self, e) -> None:  # noqa: N802 - Qt override
        if e.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.click()
            e.accept()
            return
        super().keyPressEvent(e)


class DetailToastPill(QFrame):
    """Compact non-blocking copy/action confirmation toast for DbDetailPage (zero shadow, 4-theme WCAG AA)."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("dbDetailToast")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._level = "ok"
        self._last_message = ""
        self._closed = False
        self._unbind_theme: Callable[[], None] | None = None

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 6, 12, 6)
        lay.setSpacing(6)

        self._icon = QLabel(self)
        self._icon.setObjectName("dbDetailToastIcon")
        self._icon.setFixedSize(14, 14)
        self._icon.setAlignment(Qt.AlignCenter)
        lay.addWidget(self._icon)

        self._text = QLabel("", self)
        self._text.setObjectName("dbDetailToastText")
        self._text.setTextFormat(Qt.PlainText)
        self._text.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        lay.addWidget(self._text, 1)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)

        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()
        self.hide()

    @property
    def last_message(self) -> str:
        return self._last_message

    def apply_theme(self) -> None:
        if self._closed:
            return
        t = studio_theme.token
        scale = max(85, min(150, int(getattr(studio_theme, "scale_pct", 100) or 100))) / 100.0
        f12 = max(10, int(round(12 * scale)))
        if self._level == "warn":
            bg = t("warn_bg")
            fg = ensure_wcag_fg(t("warn"), bg, min_ratio=5.2)
            icon_name = "alert"
        elif self._level == "err":
            bg = t("err_bg")
            fg = ensure_wcag_fg(t("err"), bg, min_ratio=5.2)
            icon_name = "alert"
        elif self._level == "info":
            bg = t("card2")
            fg = ensure_wcag_fg(t("text"), bg, min_ratio=5.2)
            icon_name = "info"
        else:
            bg = t("ok_bg")
            fg = ensure_wcag_fg(t("ok"), bg, min_ratio=5.2)
            icon_name = "check"
        border = t("border_strong")
        self.setStyleSheet(
            f"QFrame#dbDetailToast {{ background-color: {bg}; border: 1px solid {border};"
            f" border-radius: 10px; }}"
            f"QLabel#dbDetailToastIcon {{ background: transparent; border: none; }}"
            f"QLabel#dbDetailToastText {{ color: {fg}; font-size: {f12}px; font-weight: 600;"
            f" background: transparent; border: none; }}"
        )
        self._icon.setPixmap(studio_theme.icon(icon_name, size=14, color_override=fg).pixmap(QSize(14, 14)))
        self.update()

    def flash(self, text: str, *, duration_ms: int = 1800, level: str = "ok") -> None:
        if self._closed:
            return
        clean = redact_portal_text(str(text or "")).strip()
        if not clean:
            return
        self._level = level if level in ("ok", "info", "warn", "err") else "ok"
        self._last_message = clean
        self._text.setText(clean)
        self.apply_theme()
        self.adjustSize()
        self.place()
        self.show()
        self.raise_()
        self._hide_timer.start(max(400, int(duration_ms)))

    def place(self) -> None:
        host = self.parentWidget()
        if host is None or self._closed:
            return
        max_w = max(120, host.width() - 28)
        hint = self.sizeHint()
        w = min(max_w, max(120, hint.width() + 4))
        h = max(30, hint.height())
        actions = host.findChild(QWidget, "dbDetailActions")
        bottom_margin = 14
        if actions is not None and actions.isVisible():
            bottom_margin = max(14, actions.height() + 12)
        x = max(14, (host.width() - w) // 2)
        y = max(52, host.height() - bottom_margin - h)
        self.setGeometry(x, y, w, h)

    def shutdown(self) -> None:
        self._closed = True
        try:
            self._hide_timer.stop()
        except RuntimeError:
            pass
        unbind = self._unbind_theme
        self._unbind_theme = None
        if callable(unbind):
            try:
                unbind()
            except Exception:
                pass
        try:
            self.hide()
        except RuntimeError:
            pass


class FoldSection(QFrame):
    """Header line (chevron, title, summary) over a height-animated body; the state is per process."""

    toggled = Signal(str, bool)

    def __init__(self, key: str, title: str, name: str) -> None:
        super().__init__()
        self.key = key
        self.setObjectName(name)
        self.setAttribute(Qt.WA_StyledBackground, True)
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.header = _FoldHeader()
        self.header.setObjectName("dbDetailFoldHeader")
        self.header.setFixedHeight(FOLD_HEADER_H)
        self.header.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.header.setCursor(Qt.PointingHandCursor)
        self.header.setAccessibleName(title)
        h = QHBoxLayout(self.header)
        h.setContentsMargins(6, 0, 8, 0)
        h.setSpacing(8)
        self._chevron = QLabel()
        self._chevron.setObjectName("dbDetailFoldChevron")
        self._chevron.setFixedSize(16, 16)
        self.title_label = QLabel(title)
        self.title_label.setObjectName("dbDetailSectionTitle")
        self.summary_label = ElidedLabel("", "dbDetailFoldSummary")
        for w in (self._chevron, self.title_label, self.summary_label):
            w.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        h.addWidget(self._chevron)
        h.addWidget(self.title_label)
        h.addWidget(self.summary_label, 1)
        v.addWidget(self.header)
        self.body = QWidget()
        self.body.setObjectName("dbDetailFoldBody")
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(6, 2, 6, 14)
        self.body_layout.setSpacing(8)
        self._fold = CollapsibleSection(
            self.body, expanded=FOLD_STATE.get(key, FOLD_DEFAULTS.get(key, False)))
        self._fold.setObjectName("dbDetailFoldClip")
        v.addWidget(self._fold)
        self.header.clicked.connect(lambda: self.set_expanded(not self.expanded))
        _bind_theme_changed(self, "apply_theme")
        self.apply_theme()

    def apply_theme(self) -> None:
        """Re-apply WCAG-verified 4-theme QSS, chevron icon, and elided summary palette."""
        scale = max(100, min(150, int(getattr(studio_theme, "scale_pct", 100) or 100))) / 100.0
        header_h = FOLD_HEADER_H if scale <= 1.05 else int(round(FOLD_HEADER_H * scale))
        self.header.setFixedHeight(header_h)
        self.setStyleSheet(build_detail_section_qss(self.objectName()))
        self.refresh_icon()
        self.summary_label.apply_theme()
        self.update()

    @property
    def expanded(self) -> bool:
        return self._fold.is_expanded

    def set_expanded(self, on: bool, *, animate: bool = True) -> None:
        on = bool(on)
        if on == self.expanded:
            return
        FOLD_STATE[self.key] = on
        self._fold.set_expanded(on, animate=animate)
        self.refresh_icon()
        self.toggled.emit(self.key, on)

    def set_summary(self, text: str) -> None:
        self.summary_label.setText(text)
        self.header.setAccessibleDescription(text)

    def refresh_icon(self) -> None:
        name = "chevron_down" if self.expanded else "chevron_right"
        self._chevron.setPixmap(studio_theme.icon(name, "muted", 14).pixmap(QSize(14, 14)))


# ── images: memory only ─────────────────────────────────────────────────────
def fetch_bytes(url: str) -> bytes | None:
    """Fetch without an injected fetcher: local files, or public https with the CDN decoding."""
    if not url.startswith(("file:", "https://")):
        return None
    with urlopen(Request(url, headers={"User-Agent": FETCH_UA}), timeout=15) as resp:
        raw = resp.read(MAX_IMAGE_BYTES + 1)
    if url.startswith("https://"):
        from ...core.javdb_transport import decode_javdb_image_body

        raw = decode_javdb_image_body(raw)
    return raw


class MemImages(QObject):
    """Bounded background fetching into memory; nothing is ever written to disk."""

    loaded = Signal(str)
    failed = Signal(str)

    def __init__(self, fetcher: Callable[[str], bytes] | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._fetch = fetcher or fetch_bytes
        self._allow_local = fetcher is None
        self._scaled = _PosterCache(disk_dir=None, max_items=MAX_SCALED)
        self._last_key: dict[str, str] = {}
        self._full: OrderedDict[str, QImage] = OrderedDict()
        self._full_bytes = 0
        self._queue: deque[str] = deque()
        self._active: set[str] = set()
        self._workers: list[FnWorker] = []
        self._closed = False
        workers_list = self._workers

        def _cleanup_on_destroy(*_args) -> None:
            active = list(workers_list)
            workers_list.clear()
            for wk in active:
                if wk is None:
                    continue
                try:
                    wk.cancel()
                except (RuntimeError, AttributeError):
                    pass
                disconnect_all(wk.done)
                release(wk)

        try:
            self.destroyed.connect(_cleanup_on_destroy)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def request(self, url: str) -> None:
        if (self._closed or not url or url in self._full or url in self._active
                or url in self._queue or self._scaled.is_failed(url)):
            return
        self._queue.append(url)
        self._pump()

    def retry(self, url: str) -> None:
        """A user asked for this image again: a failure is not final, and it goes first."""
        if self._closed or not url or url in self._active or url in self._full:
            return
        self._scaled._failed.pop(url, None)
        if url in self._queue:
            self._queue.remove(url)
        self._queue.appendleft(url)
        self._pump()

    def pixmap(self, url: str, w: int, h: int, dpr: float = 1.0) -> QPixmap | None:
        """``url`` scaled into ``w`` x ``h``; None until it is loaded (then it is requested)."""
        if not url:
            return None
        key = f"{w}x{h}@{dpr:g}|{url}"
        pm = self._scaled.get(key, dpr=dpr)
        if pm is not None:
            return pm
        img = self._image(url)
        if img is None:
            self.request(url)
            return None
        box = QSize(round(w * dpr), round(h * dpr))
        pm = QPixmap.fromImage(img)
        if pm.width() > box.width() or pm.height() > box.height():
            pm = pm.scaled(box, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            pm.setDevicePixelRatio(dpr)
        self._scaled.put(key, pm)
        if len(self._last_key) > 4 * MAX_SCALED:
            self._last_key.clear()
        self._last_key[url] = key
        return pm

    def full(self, url: str) -> QPixmap | None:
        img = self._image(url)
        return None if img is None else QPixmap.fromImage(img)

    def any_pixmap(self, url: str) -> QPixmap | None:
        """The best version still in memory, without fetching."""
        pm = self.full(url)
        if pm is None and url in self._last_key:
            pm = self._scaled.get(self._last_key[url])
        return pm

    def shutdown(self) -> None:
        self._closed = True
        self._queue.clear()
        workers, self._workers = self._workers, []
        for wk in workers:
            wk.cancel()
            disconnect_all(wk.done)
            release(wk)
        self._active.clear()
        self._full.clear()
        self._full_bytes = 0
        self._last_key.clear()
        self._scaled.clear_memory()

    # ── internals ──
    def _image(self, url: str) -> QImage | None:
        img = self._full.get(url)
        if img is not None:
            self._full.move_to_end(url)
        return img

    def _work(self, url: str) -> QImage:
        if not self._allow_local and not url.startswith("https://"):
            raise ValueError("unsupported image url")
        raw = self._fetch(url)
        if not raw or len(raw) > MAX_IMAGE_BYTES:
            raise ValueError("no image data")
        img = QImage.fromData(bytes(raw))
        if img.isNull():
            raise ValueError("not an image")
        return img

    def _pump(self) -> None:
        while self._queue and len(self._active) < MAX_ACTIVE and not self._closed:
            url = self._queue.popleft()
            self._active.add(url)
            wk = FnWorker(lambda _stop, u=url: self._work(u), abandon=True)
            self._workers.append(wk)
            QObject.connect(
                wk,
                SIGNAL("done(PyObject,PyObject)"),
                self,
                lambda img, err, u=url, w=wk: self._on_worker_done(img, err, u, w),
                Qt.QueuedConnection,
            )
            wk.start()

    def _on_worker_done(self, img: object, err: object, u: str, wk: FnWorker) -> None:
        if wk is not None:
            disconnect_all(wk.done)
        release(wk)
        if wk in self._workers:
            self._workers.remove(wk)
        self._active.discard(u)
        if not shiboken6.isValid(self) or self._closed:
            return
        if err is None and isinstance(img, QImage):
            self._put(u, img)
            self.loaded.emit(u)
        else:
            self._scaled.mark_failed(u)
            self.failed.emit(u)
        self._pump()

    def _put(self, url: str, img: QImage) -> None:
        self._full[url] = img
        self._full_bytes += img.sizeInBytes()
        while len(self._full) > 1 and (len(self._full) > MAX_FULL or self._full_bytes > MAX_FULL_BYTES):
            _u, old = self._full.popitem(last=False)
            self._full_bytes -= old.sizeInBytes()
