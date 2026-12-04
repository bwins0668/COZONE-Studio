"""Parts of the DB detail panel (v0.90): duck-type/format helpers, RAM-only images, fold sections.

Images never touch the disk: scaled pixmaps live in a memory-only ``_PosterCache``, full-resolution
ones in a small bounded LRU.  Which sections are unfolded is kept per process only (``FOLD_STATE``).
"""
from __future__ import annotations

import re
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from urllib.request import Request, urlopen

from PySide6.QtCore import QDateTime, QObject, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QImage, QPainter, QPainterPath, QPixmap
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
from .motion import CollapsibleSection
from .theme import studio_theme

MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_ACTIVE = 4                        # concurrent image fetches
MAX_SCALED = 160                      # scaled pixmaps in memory
MAX_FULL = 24                         # full-resolution images in memory ...
MAX_FULL_BYTES = 96 * 1024 * 1024     # ... and their total size
FETCH_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"

FOLD_HEADER_H = 44
FOLD_DEFAULTS = {"meta": False, "magnets": True, "reviews": False, "lists": False, "related": False}
FOLD_STATE: dict[str, bool] = {}      # this process only, never saved


# ── duck-type and format helpers ────────────────────────────────────────────
def field(src, key: str, default=None):
    """Read ``key`` from a dict or an attr object (the client seam is either shape)."""
    if src is None:
        return default
    if isinstance(src, dict):
        return src.get(key, default)
    return getattr(src, key, default)


_ERR_PREFIX_RE = re.compile(r"^(?:[A-Za-z_][\w.]*(?:Error|Exception|Timeout|Warning)\s*:\s*)+")


def err_text(err) -> str:
    """FnWorker flattens exceptions to ``Type: message``; users only get the message."""
    text = str(err or "").strip()
    return _ERR_PREFIX_RE.sub("", text) or "未知错误"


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


class ElidedLabel(QLabel):
    """One line that gives way to its neighbours and ends in … when it does not fit."""

    def __init__(self, text: str, name: str) -> None:
        super().__init__(text)
        self.setTextFormat(Qt.PlainText)
        self.setObjectName(name)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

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


class FoldSection(QFrame):
    """Header line (chevron, title, summary) over a height-animated body; the state is per process."""

    toggled = Signal(str, bool)

    def __init__(self, key: str, title: str, name: str) -> None:
        super().__init__()
        self.key = key
        self.setObjectName(name)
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
        self.refresh_icon()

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

            def _done(img, err, u=url, wk=wk) -> None:
                if wk in self._workers:
                    self._workers.remove(wk)
                release(wk)
                self._active.discard(u)
                if self._closed:
                    return
                if err is None and isinstance(img, QImage):
                    self._put(u, img)
                    self.loaded.emit(u)
                else:
                    self._scaled.mark_failed(u)
                    self.failed.emit(u)
                self._pump()

            wk.done.connect(_done, Qt.QueuedConnection)
            wk.start()

    def _put(self, url: str, img: QImage) -> None:
        self._full[url] = img
        self._full_bytes += img.sizeInBytes()
        while len(self._full) > 1 and (len(self._full) > MAX_FULL or self._full_bytes > MAX_FULL_BYTES):
            _u, old = self._full.popitem(last=False)
            self._full_bytes -= old.sizeInBytes()
