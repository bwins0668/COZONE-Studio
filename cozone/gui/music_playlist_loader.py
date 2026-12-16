"""在后台线程里解析 QQ音乐 / 网易云 歌单或专辑，界面只收结果。"""
from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import is_dataclass, replace as _dc_replace
import hashlib
import math
import os
import re
import sys
import time
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, QPointF, QRect, QRectF, Qt, SIGNAL, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)

from ..core.music_artwork import (
    compose_quad_cover_mosaic as _compose_quad_cover_mosaic_bytes,
    fetch_cover_bytes,
    generate_textfree_acoustic_artwork,
    is_stale_duplicate_chart_cover,
    is_valid_image_bytes,
    resolve_track_cover_fast,
    upgrade_artwork_url_hd,
)
from ..core.music_playback import resolve_download_option
from ..core.music_playlists import fetch_playlist
from ..core.qing_gateway import shared_gateway
from .qthreads import FnWorker, disconnect_all, release


class PlaylistLoader(QObject):
    """一次只解析一个链接；新请求取消旧请求。"""

    loaded = Signal(int, object)
    failed = Signal(int, str)

    def __init__(self, *, proxy=None, parent=None, fetcher=None, cover_resolver=None, hydrate_cover: bool | None = None):
        super().__init__(parent)
        self._proxy = proxy if isinstance(proxy, str) and proxy.strip() else None
        self._fetcher = fetcher or fetch_playlist
        self._cover_resolver = cover_resolver
        self._hydrate_cover = hydrate_cover
        self._request = 0
        self._worker = None
        self._closed = False

    def set_proxy(self, proxy):
        """Update proxy used for playlist lookups after network settings change."""
        if self._closed:
            return
        normalized = proxy if isinstance(proxy, str) and proxy.strip() else None
        if normalized == self._proxy:
            return
        if self._worker is not None:
            self.cancel()
        self._proxy = normalized

    def load(self, text, *, timeout=25):
        if self._closed:
            raise RuntimeError('playlist loader is closed')
        self._cancel()
        self._request += 1
        request = self._request
        fetcher, proxy = self._fetcher, self._proxy
        cover_resolver = self._cover_resolver
        should_hydrate = (
            bool(self._hydrate_cover)
            if self._hydrate_cover is not None
            else (
                cover_resolver is not None
                or (fetcher is fetch_playlist and not os.environ.get("PYTEST_CURRENT_TEST"))
            )
        )

        def job(stop):
            result = fetcher(text, proxy=proxy, timeout=timeout, cancel=stop)
            if should_hydrate and result is not None and getattr(result, "tracks", None) and not stop():
                return _hydrate_playlist_result_cover(
                    result,
                    proxy=proxy,
                    stop=stop,
                    cover_resolver=cover_resolver,
                    timeout=min(2.4, max(0.6, float(timeout or 25) * 0.2)),
                )
            return result

        worker = self._worker = FnWorker(job, abandon=True)
        QObject.connect(
            worker,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda result, error, request=request: self._done(request, result, error),
            Qt.QueuedConnection,
        )
        worker.start()
        return request

    def _done(self, request, result, error):
        if self._closed or request != self._request:
            return
        worker, self._worker = self._worker, None
        if worker is not None:
            # done 发出于 run() 末尾，QThread 可能还没结束：交给 release 而不是丢引用。
            disconnect_all(worker.done, worker.finished)
            release(worker)
        if error is not None:
            self.failed.emit(request, _short_error(error))
            return
        if result is None or not getattr(result, 'tracks', None):
            self.failed.emit(request, '歌单/专辑里没有可解析的歌曲')
            return
        self.loaded.emit(request, result)

    def cancel(self):
        self._request += 1
        self._cancel()

    def _cancel(self):
        worker, self._worker = self._worker, None
        if worker is None:
            return
        disconnect_all(worker.done, worker.finished)
        try:
            worker.cancel()
        except RuntimeError:
            pass
        release(worker)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.cancel()


def _short_error(text):
    message = str(text or '').strip()
    for prefix in ('PlaylistCancelled: ', 'PlaylistError: ', 'PlaybackError: ', 'ValueError: ', 'OSError: '):
        if message.startswith(prefix):
            message = message[len(prefix):]
            break
    return message[:200] or '无法解析这个歌单/专辑'


class BatchDownloadResolver(QObject):
    """批量下载：逐首向匿名网关要一个直链，最多两首并行。"""

    resolved = Signal(object, object)      # CatalogItem, DownloadOption
    failed = Signal(object, str)           # CatalogItem, reason
    progress = Signal(int, int)            # done, total
    finished = Signal(int, int)            # ok, failed

    def __init__(self, *, proxy=None, parent=None, gateway_factory=None, max_workers=2):
        super().__init__(parent)
        self._proxy = proxy if isinstance(proxy, str) and proxy.strip() else None
        self._gateway_factory = gateway_factory or shared_gateway
        self._gateway = None
        self._preference = 'lossless'
        self._max = max(1, min(int(max_workers), 3))
        self._active = {}
        self._queue = deque()
        self._buffer = {}
        self._emitted = 0
        self._ok = self._failed = 0
        self._generation = 0
        self._closed = False

    @property
    def active(self):
        return bool(self._active or self._queue)

    @property
    def _total(self):
        return self._emitted + len(self._buffer) + len(self._active) + len(self._queue)

    def set_proxy(self, proxy):
        """Update proxy used by future batch downloads after settings change."""
        if self._closed:
            return
        self.cancel()
        self._proxy = proxy if isinstance(proxy, str) and proxy.strip() else None
        self._gateway = None

    def start(self, items, *, preference='lossless'):
        if self._closed:
            raise RuntimeError('batch resolver is closed')
        self.cancel()
        self._generation += 1
        self._queue = deque(enumerate(items))
        self._buffer.clear()
        self._emitted = self._ok = self._failed = 0
        self._preference = preference
        self._gateway = self._gateway_factory(self._proxy)
        if not self._queue:
            self.finished.emit(0, 0)
            return
        self._start_more()

    def _start_more(self):
        generation = self._generation
        while self._queue and len(self._active) < self._max and not self._closed:
            index, item = self._queue.popleft()
            gateway, preference = self._gateway, self._preference
            worker = FnWorker(
                lambda stop, item=item, gateway=gateway, preference=preference:
                resolve_download_option(item, preference, gateway, stop=stop, timeout=12),
                abandon=True)
            key = (generation, id(worker))
            self._active[key] = (worker, item, index)
            QObject.connect(
                worker,
                SIGNAL("done(PyObject,PyObject)"),
                self,
                lambda result, error, key=key: self._worker_done(key, result, error),
                Qt.QueuedConnection,
            )
            worker.start()

    def _worker_done(self, key, result, error):
        record = self._active.pop(key, None)
        if record is None or self._closed or key[0] != self._generation:
            return
        worker, item, index = record
        # 与 cancel() 同一套生命周期契约：先断开信号，再 release（运行中则进 orphan）。
        disconnect_all(worker.done, worker.finished)
        release(worker)
        self._buffer[index] = (item, result, error)
        self._drain()

    def _drain(self):
        """按选择顺序发结果；两个并行线程完成次序不同也不会打乱队列。"""
        while self._emitted in self._buffer:
            item, result, error = self._buffer.pop(self._emitted)
            if error is not None or result is None:
                self._failed += 1
                self.failed.emit(item, _short_error(error or '网关没有返回可下载的完整文件'))
            else:
                self._ok += 1
                self.resolved.emit(item, result)
            self._emitted += 1
            self.progress.emit(self._emitted, self._total)
        if not self._queue and not self._active and not self._buffer:
            self.finished.emit(self._ok, self._failed)
        else:
            self._start_more()

    def cancel(self):
        self._generation += 1
        for worker, _item, _index in tuple(self._active.values()):
            disconnect_all(worker.done, worker.finished)
            try:
                worker.cancel()
            except RuntimeError:
                pass
            release(worker)
        self._active.clear()
        self._queue.clear()
        self._buffer.clear()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.cancel()


_QQ_ALBUM_ID_RE = re.compile(r"T00([12])R\d+x\d+M000([A-Za-z0-9]+)", re.IGNORECASE)
_ITUNES_DIM_TAIL_RE = re.compile(r"/\d+x\d+(?:bb|bf|sr|SC\.DN01)?\.[a-z0-9]+$", re.IGNORECASE)
_DEEZER_DIM_SEG_RE = re.compile(r"/\d+x\d+-", re.IGNORECASE)

_EDITORIAL_FONT_FAMILIES: tuple[str, ...] = (
    "Microsoft YaHei UI",
    "PingFang SC",
    "HarmonyOS Sans SC",
    "Segoe UI",
    "SimHei",
)

# 12 curated high-contrast editorial palettes (top, mid, bottom, accent)
_DARK_EDITORIAL_PALETTES: tuple[
    tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]],
    ...,
] = (
    ((42, 16, 24), (78, 24, 38), (22, 12, 18), (244, 114, 140)),
    ((14, 24, 46), (24, 46, 84), (10, 16, 30), (116, 178, 255)),
    ((12, 34, 30), (20, 62, 54), (9, 22, 20), (94, 224, 182)),
    ((42, 26, 14), (78, 48, 22), (24, 16, 10), (245, 188, 96)),
    ((30, 18, 44), (56, 32, 82), (18, 12, 28), (198, 148, 255)),
    ((22, 24, 30), (40, 44, 54), (14, 16, 20), (210, 216, 228)),
    ((12, 32, 42), (20, 58, 74), (10, 20, 28), (96, 208, 232)),
    ((44, 22, 18), (82, 38, 30), (26, 14, 12), (248, 146, 116)),
    ((20, 34, 20), (36, 62, 36), (14, 22, 14), (152, 224, 132)),
    ((20, 20, 46), (38, 38, 86), (12, 12, 30), (154, 162, 255)),
    ((38, 24, 22), (68, 44, 38), (22, 14, 14), (232, 168, 138)),
    ((16, 28, 36), (30, 52, 66), (10, 18, 24), (130, 198, 230)),
)

_LIGHT_EDITORIAL_PALETTES: tuple[
    tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]],
    ...,
] = (
    ((250, 238, 241), (242, 222, 228), (234, 210, 218), (176, 42, 74)),
    ((236, 243, 252), (220, 233, 248), (208, 224, 244), (34, 88, 168)),
    ((235, 248, 243), (218, 240, 232), (206, 232, 222), (22, 118, 92)),
    ((252, 245, 234), (244, 232, 214), (236, 220, 198), (156, 92, 22)),
    ((244, 239, 252), (232, 223, 248), (222, 210, 242), (102, 54, 168)),
    ((245, 246, 248), (234, 236, 240), (224, 227, 233), (56, 62, 74)),
    ((234, 246, 250), (216, 238, 244), (204, 229, 238), (22, 108, 134)),
    ((252, 241, 236), (245, 226, 218), (237, 214, 204), (168, 66, 42)),
    ((240, 247, 238), (226, 238, 222), (214, 230, 210), (56, 114, 52)),
    ((238, 240, 252), (224, 228, 248), (212, 218, 242), (64, 72, 168)),
    ((248, 241, 237), (238, 227, 220), (228, 214, 206), (138, 76, 56)),
    ((238, 244, 248), (224, 234, 240), (212, 224, 232), (48, 96, 124)),
)


def _canonical_album_cover_key(url: str) -> tuple[str, ...]:
    """Compute a normalized album-identity key so same-album mirrors/resolutions collapse to one tile."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    path = parsed.path or ""

    if host == "y.gtimg.cn" or host.endswith(".gtimg.cn") or host == "y.qq.com":
        match = _QQ_ALBUM_ID_RE.search(path)
        if match:
            return ("qq", match.group(1), match.group(2).lower())
        return ("qq_path", path.lower())

    if host == "music.126.net" or host.endswith(".music.126.net"):
        return ("netease", path.lower())

    if host == "mzstatic.com" or host.endswith(".mzstatic.com"):
        stem = _ITUNES_DIM_TAIL_RE.sub("", path).lower()
        return ("itunes", stem)

    if host == "dzcdn.net" or host.endswith(".dzcdn.net"):
        norm_path = _DEEZER_DIM_SEG_RE.sub("/", path).lower()
        return ("deezer", norm_path)

    return ("generic", host, path.lower(), parsed.query or "")


def deduplicate_cover_urls(urls: Sequence[str], *, limit: int = 4) -> list[str]:
    """Return up to *limit* HD cover URLs belonging to distinct albums.

    Automatically upgrades each accepted URL via :func:`upgrade_artwork_url_hd`, drops invalid,
    non-public, or stale/duplicate chart URLs, and collapses cross-resolution / cross-mirror
    duplicates (e.g. QQ ``R300x300`` vs ``R500x500``, NetEase ``p1`` vs ``p2`` + ``?param=``,
    iTunes ``100x100bb`` vs ``600x600bb``) to a single canonical album entry.
    """
    try:
        cap = int(limit)
    except (TypeError, ValueError):
        cap = 4
    if cap <= 0 or not urls:
        return []

    seen_keys: set[tuple[str, ...]] = set()
    result: list[str] = []
    for raw in urls:
        if not isinstance(raw, str):
            continue
        candidates = upgrade_artwork_url_hd(raw)
        if not candidates:
            continue
        hd_url = candidates[0]
        key = _canonical_album_cover_key(hd_url)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        result.append(hd_url)
        if len(result) >= cap:
            break
    return result


def _center_crop_cover_image(pixmap: QPixmap, target_w: int, target_h: int) -> QImage:
    """Scale and center-crop *pixmap* to exact physical ``(target_w, target_h)``."""
    img = pixmap.toImage()
    img.setDevicePixelRatio(1.0)
    scaled = img.scaled(
        target_w,
        target_h,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    sx = max(0, (scaled.width() - target_w) // 2)
    sy = max(0, (scaled.height() - target_h) // 2)
    return scaled.copy(sx, sy, min(target_w, scaled.width()), min(target_h, scaled.height()))


def compose_quad_cover_mosaic(
    pixmaps: Sequence[QPixmap],
    *,
    size: int = 360,
    gap: int = 4,
    radius: int = 16,
) -> QPixmap:
    """Compose a crisp rounded 2×2 HD album cover mosaic (or sharpest full-bleed single cover).

    - Given 4+ valid pixmaps: renders a 2×2 center-cropped collage with antialiasing and a subtle
      separator gap inside a rounded clip path.
    - Given 1–3 valid pixmaps: selects the sharpest (highest pixel area) cover and renders it
      full-bleed with center-crop and rounded corners.
    - Given 0 valid pixmaps: renders a clean rounded editorial acoustic fallback of exact ``size×size``.
    """
    side = max(16, int(size or 360))
    sep = max(0, min(int(gap or 0), side // 8))
    corner = max(0.0, min(float(radius or 0), side / 2.0))

    valid: list[QPixmap] = []
    for item in (pixmaps or ()):
        if isinstance(item, QPixmap) and not item.isNull() and item.width() > 0 and item.height() > 0:
            valid.append(item)
        elif isinstance(item, QImage) and not item.isNull() and item.width() > 0 and item.height() > 0:
            pm = QPixmap.fromImage(item)
            if not pm.isNull():
                valid.append(pm)
        elif isinstance(item, (bytes, bytearray, memoryview)):
            raw = bytes(item)
            if len(raw) >= 12 and is_valid_image_bytes(raw):
                img = QImage()
                if img.loadFromData(raw) and not img.isNull() and img.width() > 0 and img.height() > 0:
                    pm = QPixmap.fromImage(img)
                    if not pm.isNull():
                        valid.append(pm)

    out = QPixmap(side, side)
    out.fill(Qt.GlobalColor.transparent)

    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    outer_rect = QRectF(0.0, 0.0, float(side), float(side))
    clip = QPainterPath()
    if corner > 0.0:
        clip.addRoundedRect(outer_rect, corner, corner)
    else:
        clip.addRect(outer_rect)
    painter.setClipPath(clip)

    if not valid:
        fallback = generate_textfree_chart_cover("mosaic-empty", dark=True, size=side)
        painter.drawPixmap(0, 0, fallback)
    elif len(valid) < 4:
        sharpest = max(valid, key=lambda pm: pm.width() * pm.height())
        cropped = _center_crop_cover_image(sharpest, side, side)
        painter.drawImage(QRect(0, 0, side, side), cropped)
    else:
        painter.fillRect(outer_rect, QColor(18, 20, 26, 240))
        w0 = (side - sep) // 2
        w1 = side - sep - w0
        h0 = (side - sep) // 2
        h1 = side - sep - h0
        rects = (
            QRect(0, 0, w0, h0),
            QRect(w0 + sep, 0, w1, h0),
            QRect(0, h0 + sep, w0, h1),
            QRect(w0 + sep, h0 + sep, w1, h1),
        )
        for tile_pix, dst_rect in zip(valid[:4], rects):
            cropped = _center_crop_cover_image(tile_pix, dst_rect.width(), dst_rect.height())
            painter.drawImage(dst_rect, cropped)

        if sep > 0:
            seam_pen = QPen(QColor(255, 255, 255, 26), 1.0)
            painter.setPen(seam_pen)
            cx = float(w0) + sep * 0.5
            cy = float(h0) + sep * 0.5
            painter.drawLine(QPointF(cx, 0.0), QPointF(cx, float(side)))
            painter.drawLine(QPointF(0.0, cy), QPointF(float(side), cy))

    painter.setClipping(False)
    painter.setPen(QPen(QColor(255, 255, 255, 28), 1.0))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    rim_rect = outer_rect.adjusted(0.5, 0.5, -0.5, -0.5)
    if corner > 0.0:
        painter.drawRoundedRect(rim_rect, max(0.0, corner - 0.5), max(0.0, corner - 0.5))
    else:
        painter.drawRect(rim_rect)
    painter.end()
    return out


_OFFSCREEN_CJK_FONT_CHECKED = False


def _ensure_cjk_font_loaded() -> None:
    """Register Windows CJK UI font when running under headless offscreen Qt with an empty font DB."""
    global _OFFSCREEN_CJK_FONT_CHECKED
    if _OFFSCREEN_CJK_FONT_CHECKED:
        return
    _OFFSCREEN_CJK_FONT_CHECKED = True
    try:
        if QFontDatabase.families():
            return
        if sys.platform == "win32":
            win_dir = os.environ.get("WINDIR") or r"C:\Windows"
            fonts_dir = os.path.join(win_dir, "Fonts")
            for fname in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf"):
                fpath = os.path.join(fonts_dir, fname)
                if os.path.isfile(fpath):
                    QFontDatabase.addApplicationFont(fpath)
    except Exception:
        pass


def _editorial_font(pixel_size: int, *, bold: bool = False) -> QFont:
    _ensure_cjk_font_loaded()
    font = QFont()
    font.setFamilies(list(_EDITORIAL_FONT_FAMILIES))
    font.setPixelSize(max(8, int(pixel_size)))
    font.setWeight(QFont.Weight.Bold if bold else QFont.Weight.Medium)
    return font


def _wrap_cjk_lines(text: str, fm: QFontMetrics, max_width: int, *, max_lines: int = 2) -> tuple[list[str], bool]:
    """Wrap CJK/Latin text into at most *max_lines* lines strictly within *max_width*.

    Returns ``(lines, fits_completely)``. Never splits mid-glyph and handles CJK strings
    without spaces as well as Latin words cleanly.
    """
    clean = " ".join(str(text or "").split())
    if not clean:
        return [], True
    if fm.horizontalAdvance(clean) <= max_width:
        return [clean], True
    if max_lines <= 1:
        return [fm.elidedText(clean, Qt.TextElideMode.ElideRight, max_width)], False

    lines: list[str] = []
    remaining = clean
    for line_idx in range(max_lines):
        if not remaining:
            break
        if fm.horizontalAdvance(remaining) <= max_width:
            lines.append(remaining)
            remaining = ""
            break
        if line_idx == max_lines - 1:
            lines.append(fm.elidedText(remaining, Qt.TextElideMode.ElideRight, max_width))
            return lines, False

        # Find longest prefix fitting max_width
        best_cut = 0
        for pos in range(1, len(remaining) + 1):
            if fm.horizontalAdvance(remaining[:pos]) <= max_width:
                best_cut = pos
            else:
                break
        if best_cut <= 0:
            best_cut = 1

        # Prefer breaking at a natural separator (middle dot, slash, dash, space) if not too early
        preferred_cut = best_cut
        min_natural = max(1, best_cut // 2)
        for sep_idx in range(best_cut, min_natural - 1, -1):
            ch = remaining[sep_idx - 1]
            if ch in (" ", "·", "/", "—", "-", "｜", "|", "：", ":"):
                preferred_cut = sep_idx
                break

        chunk = remaining[:preferred_cut].rstrip(" ·/|—-")
        rest = remaining[preferred_cut:].lstrip(" ·/|—-")
        if not chunk:
            chunk = remaining[:best_cut]
            rest = remaining[best_cut:].lstrip()
        # Avoid single-character CJK orphan on the second line when a balanced split fits cleanly
        if (
            len(rest) == 1
            and len(chunk) >= 3
            and " " not in chunk[-2:]
            and fm.horizontalAdvance(chunk[-1] + rest) <= max_width
        ):
            rest = chunk[-1] + rest
            chunk = chunk[:-1].rstrip()
        lines.append(chunk)
        remaining = rest

    return lines, not bool(remaining)


def _shift_rgb(rgb: tuple[int, int, int], dr: int, dg: int, db: int) -> QColor:
    return QColor(
        max(0, min(255, rgb[0] + dr)),
        max(0, min(255, rgb[1] + dg)),
        max(0, min(255, rgb[2] + db)),
    )


def generate_editorial_chart_cover(
    title: str,
    subtitle: str = "",
    badge: str = "",
    *,
    palette_seed: str = "",
    dark: bool = True,
    size: int = 360,
) -> QPixmap:
    """Generate a high-contrast typographic vector chart cover with acoustic wave geometry.

    Guarantees unclipped CJK typography across all sizes via ``QFontMetrics`` auto-fitting and
    elision, eliminating stale duplicate covers and cropped bitmap text artifacts.
    """
    side = max(48, int(size or 360))
    clean_title = str(title or "").strip()
    clean_sub = str(subtitle or "").strip()
    clean_badge = str(badge or "").strip()
    seed = str(palette_seed or clean_title or clean_sub or clean_badge or "editorial").strip()
    digest = hashlib.sha256(seed.encode("utf-8")).digest()

    palettes = _DARK_EDITORIAL_PALETTES if dark else _LIGHT_EDITORIAL_PALETTES
    base_top, base_mid, base_bot, base_accent = palettes[digest[0] % len(palettes)]

    # Subtle deterministic tonal jitter so different seeds stay visibly distinct within contrast bounds
    j_r = (digest[1] % 13) - 6
    j_g = (digest[2] % 13) - 6
    j_b = (digest[3] % 13) - 6
    c_top = _shift_rgb(base_top, j_r, j_g, j_b)
    c_mid = _shift_rgb(base_mid, j_r // 2, j_g // 2, j_b // 2)
    c_bot = _shift_rgb(base_bot, -(j_r // 2), -(j_g // 2), -(j_b // 2))
    c_accent = QColor(*base_accent)

    out = QPixmap(side, side)
    out.fill(c_bot)

    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    rect = QRectF(0.0, 0.0, float(side), float(side))

    # 1) Diagonal editorial base gradient
    bg_grad = QLinearGradient(0.0, 0.0, float(side), float(side))
    bg_grad.setColorAt(0.0, c_top)
    bg_grad.setColorAt(0.54, c_mid)
    bg_grad.setColorAt(1.0, c_bot)
    painter.fillRect(rect, bg_grad)

    # 2) Upper-right ambient radial bloom
    glow_cx = side * (0.68 + (digest[4] % 16) / 100.0)
    glow_cy = side * (0.22 + (digest[5] % 16) / 100.0)
    glow = QRadialGradient(QPointF(glow_cx, glow_cy), side * 0.72)
    glow_hi = QColor(c_accent)
    glow_hi.setAlpha(46 if dark else 34)
    glow_lo = QColor(c_accent)
    glow_lo.setAlpha(0)
    glow.setColorAt(0.0, glow_hi)
    glow.setColorAt(1.0, glow_lo)
    painter.fillRect(rect, glow)

    # 3) Concentric acoustic resonance arcs
    painter.setBrush(Qt.BrushStyle.NoBrush)
    for ring_idx, ratio in enumerate((0.18, 0.30, 0.43, 0.58)):
        ring_col = QColor(c_accent if ring_idx % 2 == 0 else (QColor(255, 255, 255) if dark else QColor(24, 28, 36)))
        ring_col.setAlpha((34 if dark else 26) - ring_idx * 4)
        painter.setPen(QPen(ring_col, max(0.9, side * 0.0032)))
        rad = side * ratio
        painter.drawEllipse(QPointF(glow_cx, glow_cy), rad, rad)

    # 4) Smooth multi-harmonic acoustic waves across the canvas
    phase_base = (digest[6] / 255.0) * math.tau
    freq_mul = 1.65 + (digest[7] % 9) * 0.14
    wave_y_base = side * (0.43 if (clean_title or clean_sub) else 0.50)
    samples = max(48, min(96, side // 4))
    for w_idx, (amp_f, y_shift, alpha_d, alpha_l, width_f) in enumerate((
        (0.055, -0.04, 42, 34, 0.0045),
        (0.042, 0.01, 62, 46, 0.0055),
        (0.028, 0.055, 30, 24, 0.0035),
    )):
        path = QPainterPath()
        phase = phase_base + w_idx * 1.15
        amp = side * amp_f
        yc = wave_y_base + side * y_shift
        for step in range(samples + 1):
            t = step / float(samples)
            x = t * side
            envelope = math.sin(t * math.pi) ** 0.7
            y = (
                yc
                + math.sin(t * math.tau * freq_mul + phase) * amp * envelope
                + math.cos(t * math.tau * (freq_mul * 0.5) - phase * 0.7) * (amp * 0.36) * envelope
            )
            if step == 0:
                path.moveTo(x, y)
            else:
                path.lineTo(x, y)
        wave_col = QColor(c_accent if w_idx == 1 else (QColor(255, 255, 255) if dark else QColor(32, 38, 48)))
        wave_col.setAlpha(alpha_d if dark else alpha_l)
        painter.setPen(QPen(wave_col, max(1.0, side * width_f), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawPath(path)

    # 5) Subtle bottom typography scrim ensuring high contrast over waves
    scrim = QLinearGradient(0.0, side * 0.44, 0.0, float(side))
    scrim_top = QColor(c_bot)
    scrim_top.setAlpha(0)
    scrim_bot = QColor(c_bot)
    scrim_bot.setAlpha(185 if dark else 175)
    scrim.setColorAt(0.0, scrim_top)
    scrim.setColorAt(1.0, scrim_bot)
    painter.fillRect(QRectF(0.0, side * 0.44, float(side), side * 0.56), scrim)

    pad = max(12, int(round(side * 0.08)))
    avail_w = max(24, side - 2 * pad)

    # 6) Minimalist 5-bar acoustic equalizer emblem at top-right
    bar_w = max(2.2, side * 0.011)
    bar_gap = max(2.0, side * 0.010)
    bar_max_h = max(10.0, side * 0.058)
    eq_w = 5 * bar_w + 4 * bar_gap
    eq_x0 = side - pad - eq_w
    eq_y_bot = pad + bar_max_h + 2.0
    painter.setPen(Qt.PenStyle.NoPen)
    eq_col = QColor(c_accent)
    eq_col.setAlpha(195 if dark else 185)
    painter.setBrush(eq_col)
    for b_idx in range(5):
        h_ratio = 0.36 + ((digest[(8 + b_idx) % len(digest)] % 65) / 100.0)
        bh = max(3.5, bar_max_h * min(1.0, h_ratio))
        bx = eq_x0 + b_idx * (bar_w + bar_gap)
        painter.drawRoundedRect(QRectF(bx, eq_y_bot - bh, bar_w, bh), bar_w * 0.5, bar_w * 0.5)

    # 7) Top-left Editorial Badge Pill
    badge_bottom = float(pad)
    if clean_badge:
        badge_px = max(9, int(round(side * 0.036)))
        bf = _editorial_font(badge_px, bold=True)
        bfm = QFontMetrics(bf)
        max_badge_text_w = max(20, int(avail_w - eq_w - side * 0.055))
        btxt = bfm.elidedText(clean_badge, Qt.TextElideMode.ElideRight, max_badge_text_w)
        pill_pad_x = max(8, int(round(side * 0.028)))
        pill_h = max(18, bfm.height() + max(6, int(round(side * 0.022))))
        pill_w = min(float(avail_w - eq_w - 8.0), float(bfm.horizontalAdvance(btxt) + 2 * pill_pad_x))
        pill_w = max(pill_w, 24.0)
        pill_rect = QRectF(float(pad), float(pad), pill_w, float(pill_h))
        pill_bg = QColor(255, 255, 255, 26) if dark else QColor(18, 22, 30, 18)
        pill_border = QColor(c_accent)
        pill_border.setAlpha(120 if dark else 110)
        painter.setPen(QPen(pill_border, 1.0))
        painter.setBrush(pill_bg)
        painter.drawRoundedRect(pill_rect, pill_h * 0.5, pill_h * 0.5)
        painter.setFont(bf)
        painter.setPen(QColor(246, 248, 252) if dark else QColor(18, 22, 30))
        painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, btxt)
        badge_bottom = pill_rect.bottom()

    # 8) Typography zone (guaranteed unclipped CJK title + accent bar + subtitle)
    fg_primary = QColor(246, 248, 252) if dark else QColor(18, 22, 30)
    fg_secondary = QColor(214, 220, 232) if dark else QColor(58, 66, 78)

    if clean_title or clean_sub:
        # Reserve bottom area for subtitle first so title & subtitle never collide or clip
        sub_lines: list[str] = []
        sub_h = 0.0
        sub_font = _editorial_font(max(9, int(round(side * 0.040))), bold=False)
        sub_fm = QFontMetrics(sub_font)
        if clean_sub:
            sub_lines, _ = _wrap_cjk_lines(clean_sub, sub_fm, avail_w, max_lines=2)
            sub_line_h = float(sub_fm.height() + max(2, int(round(side * 0.008))))
            sub_h = len(sub_lines) * sub_line_h

        rule_h = max(2.5, side * 0.0095)
        rule_gap_top = max(6.0, side * 0.026)
        rule_gap_bot = max(6.0, side * 0.024) if sub_lines else 0.0
        bottom_limit = float(side - pad)
        sub_top_y = bottom_limit - sub_h
        rule_y = sub_top_y - rule_gap_bot - rule_h
        title_bottom_limit = rule_y - rule_gap_top if clean_title else rule_y
        title_top_min = max(badge_bottom + max(10.0, side * 0.045), side * 0.34)
        max_title_h = max(20.0, title_bottom_limit - title_top_min)

        title_lines: list[str] = []
        chosen_tf = _editorial_font(max(12, int(round(side * 0.095))), bold=True)
        chosen_line_h = float(QFontMetrics(chosen_tf).height())

        if clean_title:
            max_px = max(14, int(round(side * 0.112)))
            min_px = max(10, int(round(side * 0.056)))
            for px in range(max_px, min_px - 1, -1):
                tf = _editorial_font(px, bold=True)
                fm = QFontMetrics(tf)
                lines, fits = _wrap_cjk_lines(clean_title, fm, avail_w, max_lines=2)
                line_h = float(fm.height() + max(2, int(round(px * 0.14))))
                total_h = len(lines) * line_h
                max_adv = max(
                    (max(fm.horizontalAdvance(ln), fm.boundingRect(ln).width()) for ln in lines),
                    default=0,
                )
                if fits and total_h <= max_title_h and max_adv <= avail_w:
                    chosen_tf = tf
                    chosen_line_h = line_h
                    title_lines = lines
                    break
            if not title_lines:
                chosen_tf = _editorial_font(min_px, bold=True)
                fm = QFontMetrics(chosen_tf)
                title_lines, _ = _wrap_cjk_lines(clean_title, fm, avail_w, max_lines=2)
                chosen_line_h = float(fm.height() + max(2, int(round(min_px * 0.14))))

            total_title_h = len(title_lines) * chosen_line_h
            title_y = max(title_top_min, title_bottom_limit - total_title_h)
            painter.setFont(chosen_tf)
            painter.setPen(fg_primary)
            for idx, line in enumerate(title_lines):
                line_rect = QRectF(
                    float(pad),
                    title_y + idx * chosen_line_h,
                    float(avail_w),
                    chosen_line_h,
                )
                painter.drawText(
                    line_rect,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    line,
                )

        # Short horizontal accent rule
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(c_accent)
        painter.drawRoundedRect(
            QRectF(float(pad), rule_y, max(20.0, side * 0.145), rule_h),
            rule_h * 0.5,
            rule_h * 0.5,
        )

        # Subtitle lines strictly inside [pad, side - pad]
        if sub_lines:
            painter.setFont(sub_font)
            painter.setPen(fg_secondary)
            sub_line_h = float(sub_fm.height() + max(2, int(round(side * 0.008))))
            for idx, line in enumerate(sub_lines):
                srect = QRectF(
                    float(pad),
                    sub_top_y + idx * sub_line_h,
                    float(avail_w),
                    sub_line_h,
                )
                painter.drawText(
                    srect,
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    line,
                )
    else:
        # Pure acoustic vinyl emblem when no text is provided
        center = QPointF(side * 0.5, side * 0.5)
        rad = side * 0.26
        painter.setPen(QPen(QColor(c_accent), max(1.2, side * 0.005)))
        painter.setBrush(QColor(16, 18, 24, 150) if dark else QColor(255, 255, 255, 165))
        painter.drawEllipse(center, rad, rad)
        painter.setBrush(c_accent)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(center, rad * 0.24, rad * 0.24)

    # 9) Crisp 1px inner editorial border hairline
    painter.setBrush(Qt.BrushStyle.NoBrush)
    rim_col = QColor(255, 255, 255, 24) if dark else QColor(18, 22, 30, 22)
    painter.setPen(QPen(rim_col, 1.0))
    painter.drawRect(rect.adjusted(0.5, 0.5, -0.5, -0.5))

    painter.end()
    return out


def _extract_track_cover_meta(track: object) -> tuple[str, str, str, str, str, str]:
    """Extract ``(cover_url, title, artist, album, source, rid)`` from a track object or dict."""
    if isinstance(track, dict):
        cov = str(track.get("cover_url") or track.get("artwork_url") or "").strip()
        title = str(track.get("title") or track.get("name") or "").strip()
        artist_val = track.get("artist") or track.get("creators") or ""
        if isinstance(artist_val, (list, tuple)):
            artist = " / ".join(str(x).strip() for x in artist_val if str(x).strip())
        else:
            artist = str(artist_val or "").strip()
        album = str(track.get("album") or "").strip()
        source = str(track.get("source") or track.get("provider_id") or "").strip()
        rid = str(track.get("rid") or track.get("item_id") or "").strip()
        return cov, title, artist, album, source, rid

    cov = str(getattr(track, "cover_url", "") or getattr(track, "artwork_url", "") or "").strip()
    title = str(getattr(track, "title", "") or getattr(track, "name", "") or "").strip()
    creators = getattr(track, "creators", None)
    if creators and isinstance(creators, (list, tuple)):
        artist = " / ".join(str(x).strip() for x in creators if str(x).strip())
    else:
        artist = str(getattr(track, "artist", "") or "").strip()
    album = str(getattr(track, "album", "") or "").strip()
    source = str(getattr(track, "source", "") or getattr(track, "provider_id", "") or "").strip()
    rid = str(getattr(track, "rid", "") or getattr(track, "item_id", "") or "").strip()
    return cov, title, artist, album, source, rid


def _hydrate_playlist_result_cover(
    result: object,
    *,
    proxy: str | None = None,
    stop=None,
    cover_resolver=None,
    timeout: float = 2.4,
) -> object:
    """Ensure a parsed Playlist carries a non-stale HD cover URL via fast artwork fallback.

    Never raises or fails the playlist load when cover hydration fails or times out.
    """
    try:
        raw_cover = str(getattr(result, "cover_url", "") or "").strip()
        if raw_cover and not is_stale_duplicate_chart_cover(raw_cover):
            cands = upgrade_artwork_url_hd(raw_cover, prefer_size=500)
            if cands:
                if cands[0] != raw_cover and is_dataclass(result):
                    return _dc_replace(result, cover_url=cands[0])
                return result

        tracks = getattr(result, "tracks", None) or ()
        track_urls = [
            _extract_track_cover_meta(tr)[0]
            for tr in tracks[:12]
        ]
        deduped = deduplicate_cover_urls(track_urls, limit=1)
        hydrated = deduped[0] if deduped else ""

        if not hydrated and (stop is None or not stop()):
            resolver = cover_resolver or resolve_track_cover_fast
            budget = max(0.3, min(float(timeout or 2.4), 5.0))
            deadline = time.monotonic() + budget
            for tr in tracks[:3]:
                if stop is not None and stop():
                    break
                rem = deadline - time.monotonic()
                if rem <= 0.12:
                    break
                _cov, t_title, t_artist, t_album, t_src, t_rid = _extract_track_cover_meta(tr)
                if not t_title and not t_album:
                    continue
                try:
                    cand = str(
                        resolver(
                            t_title,
                            t_artist,
                            t_album,
                            source=t_src,
                            rid=t_rid,
                            proxy=proxy,
                            timeout=min(rem, 2.0),
                        )
                        or ""
                    ).strip()
                except Exception:
                    cand = ""
                if cand and not is_stale_duplicate_chart_cover(cand):
                    up = upgrade_artwork_url_hd(cand, prefer_size=500)
                    if up:
                        hydrated = up[0]
                        break

            if not hydrated and (stop is None or not stop()):
                rem = deadline - time.monotonic()
                pl_title = str(getattr(result, "title", "") or "").strip()
                pl_creator = str(getattr(result, "creator", "") or "").strip()
                if pl_title and rem > 0.12:
                    try:
                        cand = str(
                            resolver(pl_title, pl_creator, "", proxy=proxy, timeout=min(rem, 1.8)) or ""
                        ).strip()
                    except Exception:
                        cand = ""
                    if cand and not is_stale_duplicate_chart_cover(cand):
                        up = upgrade_artwork_url_hd(cand, prefer_size=500)
                        if up:
                            hydrated = up[0]

        if hydrated and is_dataclass(result):
            return _dc_replace(result, cover_url=hydrated)
        return result
    except Exception:
        return result


def generate_textfree_chart_cover(
    seed_key: str,
    *,
    size: int = 320,
    dark: bool = True,
) -> QPixmap:
    """Render a crisp text-free studio acoustic QPixmap via :func:`generate_textfree_acoustic_artwork`."""
    side = max(32, min(int(size or 320), 1024))
    raw = generate_textfree_acoustic_artwork(seed_key, size=side, dark=dark)
    img = QImage()
    if raw and img.loadFromData(raw) and not img.isNull():
        pm = QPixmap.fromImage(img)
        if not pm.isNull():
            return pm
    return generate_editorial_chart_cover("", "", "", palette_seed=seed_key or "chart", dark=dark, size=side)


def hydrate_playlist_cover_bytes(
    cover_url: str = "",
    *,
    tracks: Sequence[object] = (),
    title: str = "",
    artist: str = "",
    seed_key: str = "",
    size: int = 320,
    dark: bool = True,
    proxy: str | None = None,
    timeout: float = 2.4,
    cover_fetcher=None,
    cover_resolver=None,
) -> bytes:
    """Hydrate a playlist/chart cover with graceful fast artwork fallback on failure or timeout.

    1. Attempts the primary *cover_url* (when public & non-stale) within a bounded slice of *timeout*.
    2. When the chart cover is missing, stale, fails, or times out, hydrates up to 4 distinct album
       covers from *tracks* (using existing track URLs + fast :func:`resolve_track_cover_fast`
       fallback) and composes a sharp 2×2 quad mosaic PNG via :func:`compose_quad_cover_mosaic`.
    3. When offline or every endpoint times out, falls back cleanly to text-free acoustic artwork
       PNG bytes (:func:`generate_textfree_acoustic_artwork`). Never raises.
    """
    side = max(32, min(int(size or 320), 1024))
    fallback_seed = str(seed_key or title or cover_url or "playlist-cover").strip() or "playlist-cover"
    try:
        budget = max(0.3, min(float(timeout or 2.4), 10.0))
        deadline = time.monotonic() + budget
        fetch_fn = cover_fetcher or fetch_cover_bytes
        resolve_fn = cover_resolver or resolve_track_cover_fast

        def _try_fetch(url: str, max_slice: float) -> bytes:
            rem = deadline - time.monotonic()
            if rem <= 0.08 or not url:
                return b""
            try:
                raw = fetch_fn(url, timeout=min(rem, max_slice), proxy=proxy)
            except Exception:
                return b""
            if isinstance(raw, (bytes, bytearray, memoryview)):
                data = bytes(raw)
                if is_valid_image_bytes(data):
                    return data
            return b""

        # 1) Primary chart/playlist cover (if non-stale & public)
        raw_primary = str(cover_url or "").strip()
        if raw_primary and not is_stale_duplicate_chart_cover(raw_primary):
            for cand in upgrade_artwork_url_hd(raw_primary, prefer_size=max(500, side)):
                data = _try_fetch(cand, max_slice=min(1.5, budget * 0.55))
                if data:
                    return data

        # 2) Track-derived HD covers + fast live artwork fallback -> 2x2 quad mosaic
        fetched: list[bytes] = []
        seen_keys: set[tuple[str, ...]] = set()
        pending_tracks: list[tuple[str, str, str, str, str]] = []

        for tr in (tracks or ())[:12]:
            t_cov, t_title, t_artist, t_album, t_src, t_rid = _extract_track_cover_meta(tr)
            got_for_track = False
            if t_cov and not is_stale_duplicate_chart_cover(t_cov):
                up_list = upgrade_artwork_url_hd(t_cov, prefer_size=max(500, side))
                if up_list:
                    key = _canonical_album_cover_key(up_list[0])
                    if key not in seen_keys:
                        data = _try_fetch(up_list[0], max_slice=1.1)
                        if data:
                            seen_keys.add(key)
                            fetched.append(data)
                            got_for_track = True
            if not got_for_track and (t_title or t_album):
                pending_tracks.append((t_title, t_artist, t_album, t_src, t_rid))
            if len(fetched) >= 4 or (deadline - time.monotonic()) <= 0.08:
                break

        for t_title, t_artist, t_album, t_src, t_rid in pending_tracks:
            if len(fetched) >= 4:
                break
            rem = deadline - time.monotonic()
            if rem <= 0.12:
                break
            try:
                resolved_url = str(
                    resolve_fn(
                        t_title,
                        t_artist,
                        t_album,
                        source=t_src,
                        rid=t_rid,
                        proxy=proxy,
                        timeout=min(rem, 1.4),
                    )
                    or ""
                ).strip()
            except Exception:
                resolved_url = ""
            if not resolved_url or is_stale_duplicate_chart_cover(resolved_url):
                continue
            up_list = upgrade_artwork_url_hd(resolved_url, prefer_size=max(500, side))
            if not up_list:
                continue
            key = _canonical_album_cover_key(up_list[0])
            if key in seen_keys:
                continue
            data = _try_fetch(up_list[0], max_slice=1.1)
            if data:
                seen_keys.add(key)
                fetched.append(data)

        if not fetched and str(title or "").strip():
            rem = deadline - time.monotonic()
            if rem > 0.12:
                try:
                    resolved_url = str(
                        resolve_fn(
                            str(title).strip(),
                            str(artist or "").strip(),
                            "",
                            proxy=proxy,
                            timeout=min(rem, 1.4),
                        )
                        or ""
                    ).strip()
                except Exception:
                    resolved_url = ""
                if resolved_url and not is_stale_duplicate_chart_cover(resolved_url):
                    for cand in upgrade_artwork_url_hd(resolved_url, prefer_size=max(500, side)):
                        data = _try_fetch(cand, max_slice=1.1)
                        if data:
                            fetched.append(data)
                            break

        if fetched:
            return _compose_quad_cover_mosaic_bytes(fetched[:4], size=side)
    except Exception:
        pass

    return generate_textfree_acoustic_artwork(fallback_seed, size=side, dark=dark)


def hydrate_playlist_cover_pixmap(
    cover_url: str = "",
    *,
    tracks: Sequence[object] = (),
    title: str = "",
    artist: str = "",
    seed_key: str = "",
    size: int = 320,
    dark: bool = True,
    proxy: str | None = None,
    timeout: float = 2.4,
    cover_fetcher=None,
    cover_resolver=None,
) -> QPixmap:
    """Hydrate a playlist/chart cover as a non-null ``QPixmap`` with fast artwork & text-free fallback."""
    side = max(32, min(int(size or 320), 1024))
    raw = hydrate_playlist_cover_bytes(
        cover_url,
        tracks=tracks,
        title=title,
        artist=artist,
        seed_key=seed_key,
        size=side,
        dark=dark,
        proxy=proxy,
        timeout=timeout,
        cover_fetcher=cover_fetcher,
        cover_resolver=cover_resolver,
    )
    img = QImage()
    if raw and img.loadFromData(raw) and not img.isNull():
        pm = QPixmap.fromImage(img)
        if not pm.isNull():
            return pm
    return generate_textfree_chart_cover(seed_key or title or "playlist-cover", size=side, dark=dark)


__all__ = [
    'BatchDownloadResolver',
    'PlaylistLoader',
    'compose_quad_cover_mosaic',
    'deduplicate_cover_urls',
    'generate_editorial_chart_cover',
    'generate_textfree_chart_cover',
    'hydrate_playlist_cover_bytes',
    'hydrate_playlist_cover_pixmap',
]
